"""exchange_settlement_admin pins (#3114) — the needs_review_sweep operator
recovery surface: audit columns, selector, lane detection, verb gates."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_admin as admin

BUYER = "0x" + "11" * 20
SELLER = "0x" + "22" * 20
TREASURY = "0x" + "33" * 20
LOCK_HASH = "0x" + "ab" * 32


def _insert(**over):
    args = {
        "kind": "trade",
        "ref_id": 1,
        "buy_order_id": 10,
        "sell_order_id": 20,
        "buyer_address": BUYER,
        "seller_address": SELLER,
        "seller_eth_address": "0x" + "44" * 20,
        "amount_ait": Decimal("5"),
        "eth_amount": Decimal("0.0005"),
        "fee_ait": Decimal("0.01"),
        "lock_tx_hash": LOCK_HASH,
    }
    args.update(over)
    return bridge_db.insert_exchange_settlement(args.pop("kind"), args.pop("ref_id"), **args)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setattr(bridge_db, "DB_PATH", db_path)
    bridge_db.init_db()
    return db_path


def _by_id(settlement_id):
    conn = sqlite3.connect(bridge_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM exchange_settlements WHERE id = ?", (settlement_id,))
    r = cur.fetchone()
    conn.close()
    return dict(r) if r else None


def _intent_blob(to: str, reason: str, nonce: int = 7) -> str:
    return json.dumps(
        {
            "to": to,
            "amount": "1",
            "fee": "0",
            "nonce": nonce,
            "payload": {"exs_ref": "exs_x", "reason": reason},
            "signature": "ab" * 65,
        }
    )


# --- schema: audit columns exist and are writable -------------------------


def test_audit_columns_present_and_writable(ledger):
    sid = _insert()
    assert sid
    ok = bridge_db.update_exchange_settlement(
        sid,
        "needs_review_sweep",
        error="operator:test note",
        expected_statuses={"locked"},
        resolved_by="op1",
        resolved_at="2026-11-28T00:00:00Z",
        operator_note="checked on-chain",
    )
    # 'locked' -> 'needs_review_sweep' is not a machine transition, but the
    # write path itself must accept the audit fields (CAS allows any status).
    assert ok
    row = _by_id(sid)
    assert row["resolved_by"] == "op1"
    assert row["operator_note"] == "checked on-chain"
    assert row["resolved_at"] == "2026-11-28T00:00:00Z"


def test_legacy_db_gains_audit_columns(tmp_path, monkeypatch):
    """A pre-#3114 ledger (no audit columns) must gain them via init_db."""
    db_path = str(tmp_path / "old.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE exchange_settlements (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'locked', error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(kind, ref_id))"""
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(bridge_db, "DB_PATH", db_path)
    bridge_db.init_db()
    cols = {r[1] for r in sqlite3.connect(db_path).execute("PRAGMA table_info(exchange_settlements)")}
    assert {"resolved_by", "resolved_at", "operator_note"} <= cols


# --- selector --------------------------------------------------------------


def test_find_by_id_and_lock_tx_hash(ledger):
    sid = _insert()
    assert bridge_db.find_exchange_settlements(sid)[0]["id"] == sid
    assert bridge_db.find_exchange_settlements(LOCK_HASH)[0]["id"] == sid
    assert bridge_db.find_exchange_settlements("0x" + "ff" * 32) == []


# --- lane detection ---------------------------------------------------------


def _parked_row(**over):
    args = {
        "kind": "trade",
        "ref_id": 1,
        "buy_order_id": 10,
        "sell_order_id": 20,
        "buyer_address": BUYER,
        "seller_address": SELLER,
        "seller_eth_address": "0x" + "44" * 20,
        "amount_ait": Decimal("5"),
        "eth_amount": Decimal("0.0005"),
        "fee_ait": Decimal("0.01"),
        "lock_tx_hash": LOCK_HASH,
    }
    args.update(over)
    kind, ref_id = args.pop("kind"), args.pop("ref_id")
    sid = bridge_db.insert_exchange_settlement(kind, ref_id, **args)
    bridge_db.update_exchange_settlement(
        sid,
        "needs_review_sweep",
        escrow_out_nonce=7,
        escrow_out_tx=_intent_blob(BUYER, "settling"),
        expected_statuses={"locked"},
    )
    return sid


def test_lane_from_reason_settle_and_refund(ledger):
    sid = _parked_row()
    row = _by_id(sid)
    assert admin._sweep_lane(row) == "settle"

    sid2 = _insert(ref_id=2)
    bridge_db.update_exchange_settlement(
        sid2,
        "needs_review_sweep",
        escrow_out_nonce=3,
        escrow_out_tx=_intent_blob(SELLER, "refunding"),
        expected_statuses={"locked"},
    )
    row2 = _by_id(sid2)
    # kind/ref lookup: _by_id works off id
    assert admin._sweep_lane(row2) == "refund"


def test_lane_reason_beats_recipient(ledger):
    """payload.reason is authoritative — a blob addressed to a non-party
    address (or treasury) still resolves its lane from the recorded reason."""
    sid = _parked_row()
    row = _by_id(sid)
    row["escrow_out_tx"] = _intent_blob("0x" + "99" * 20, "queued_fee_settle")
    assert admin._sweep_lane(row) == "settle"
    row["escrow_out_tx"] = _intent_blob("0x" + "99" * 20, "refunding")
    assert admin._sweep_lane(row) == "refund"


def test_lane_falls_back_to_recipient(ledger):
    sid = _parked_row()
    row = _by_id(sid)
    row["escrow_out_tx"] = _intent_blob(BUYER, "")  # no reason
    assert admin._sweep_lane(row) == "settle"
    row["escrow_out_tx"] = _intent_blob(SELLER, "")
    assert admin._sweep_lane(row) == "refund"
    row["escrow_out_tx"] = "{not json"
    assert admin._sweep_lane(row) is None


# --- verb gates -------------------------------------------------------------


def _args(**kw):
    base = {"ref": None, "tx": "0x" + "77" * 32, "reason": "test", "note": "note", "operator": "op", "confirm": False}
    base.update(kw)
    return SimpleNamespace(**base)


def test_requeue_dry_run_then_confirm_writes_lane(ledger):
    sid = _parked_row()
    fake_mon = SimpleNamespace(
        _exchange_config=lambda: SimpleNamespace(escrow=SimpleNamespace(treasury_address=TREASURY), seal_depth=3)
    )

    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid)))
    assert rc == 0
    assert _by_id(sid)["status"] == "needs_review_sweep"  # dry-run wrote nothing

    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid, confirm=True)))
    assert rc == 0
    row = _by_id(sid)
    assert row["status"] == "settling"
    assert row["resolved_by"] == "op"
    assert row["operator_note"] == "note"
    assert "operator:requeue" in (row["error"] or "")


def test_requeue_refuses_non_gated_status(ledger):
    sid = _insert()
    bridge_db.update_exchange_settlement(sid, "settling", expected_statuses={"locked"})
    fake_mon = SimpleNamespace(_exchange_config=lambda: None)
    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid, confirm=True)))
    assert rc == 1


def test_write_off_only_pre_release(ledger):
    sid = _insert()
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 0
    assert _by_id(sid)["status"] == "failed"

    sid2 = _insert(ref_id=2)
    bridge_db.update_exchange_settlement(sid2, "released", expected_statuses={"locked"})
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid2, confirm=True)))
    assert rc == 1
    assert _by_id(sid2)["status"] == "released"


def test_write_off_refuses_parked_row(ledger):
    sid = _parked_row()
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_confirm_swept_verifies_then_requeues_lane(ledger):
    sid = _parked_row()
    fake_mon = SimpleNamespace(
        _exchange_config=lambda: SimpleNamespace(escrow=SimpleNamespace(treasury_address=TREASURY), seal_depth=3)
    )
    outflow = {"tx_hash": "0x" + "77" * 32, "nonce": 7}
    fake_drv = SimpleNamespace()

    async def _find(cfg, nonce, to, amount, ref):
        return outflow

    fake_drv._find_escrow_outflow = _find
    fake_sellmon = SimpleNamespace()

    async def _gate(depth, tx):
        return "sealed"

    fake_sellmon._outflow_terminal_gate = _gate

    # wrong hash refused
    rc = asyncio.run(
        admin._cmd_confirm_swept(bridge_db, fake_mon, fake_drv, fake_sellmon, _args(ref=sid, tx="0x" + "99" * 32))
    )
    assert rc == 1

    rc = asyncio.run(admin._cmd_confirm_swept(bridge_db, fake_mon, fake_drv, fake_sellmon, _args(ref=sid, confirm=True)))
    assert rc == 0
    row = _by_id(sid)
    assert row["status"] == "settling"
    assert "operator:confirm-swept" in (row["error"] or "")


def test_confirm_swept_refuses_unsealed_gate(ledger):
    sid = _parked_row()
    fake_mon = SimpleNamespace(
        _exchange_config=lambda: SimpleNamespace(escrow=SimpleNamespace(treasury_address=TREASURY), seal_depth=3)
    )
    fake_drv = SimpleNamespace()

    async def _find(cfg, nonce, to, amount, ref):
        return {"tx_hash": "0x" + "77" * 32, "nonce": 7}

    fake_drv._find_escrow_outflow = _find
    fake_sellmon = SimpleNamespace()

    async def _gate(depth, tx):
        return "wait"

    fake_sellmon._outflow_terminal_gate = _gate
    rc = asyncio.run(admin._cmd_confirm_swept(bridge_db, fake_mon, fake_drv, fake_sellmon, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"
