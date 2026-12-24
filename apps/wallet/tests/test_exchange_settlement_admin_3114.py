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
        eth_tx_hash="0x" + "ed" * 32,
        release_nonce=7,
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


def _lock_state(monkeypatch, state):
    """Stub the driver's raw lock probe for write-off tests (#3366, reseamed
    in #5016: the command repeats ``_probe_lock_tx`` itself, gated on a
    readable chain head)."""
    from wallet_app.bridge import exchange_settlement_driver as drv
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    async def _fake(tx_hash):
        return state, {"tx_hash": tx_hash} if state == "ok" else None

    async def _head():
        return 1000

    async def _block_at(height):
        # #5151: write-off competence-checks the newest sealed block's age
        # before trusting absence — a synced node stamps it now.
        from wallet_app.utc_time import utc_now

        return {"height": int(height), "hash": "0x" + "cc" * 32, "timestamp": utc_now().isoformat()}

    monkeypatch.setattr(drv, "_probe_lock_tx", _fake)
    monkeypatch.setattr(sellmon, "_chain_height", _head)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block_at)
    monkeypatch.setattr(admin, "_WRITE_OFF_PROOF_INTERVAL_S", 0, raising=False)


def test_write_off_only_pre_release(ledger, monkeypatch):
    _lock_state(monkeypatch, "reorged")
    sid = _insert()
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 0
    assert _by_id(sid)["status"] == "failed"

    sid2 = _insert(ref_id=2)
    bridge_db.update_exchange_settlement(sid2, "released", expected_statuses={"locked"})
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid2, confirm=True)))
    assert rc == 1
    assert _by_id(sid2)["status"] == "released"


def test_write_off_refuses_parked_row(ledger, monkeypatch):
    _lock_state(monkeypatch, "reorged")
    sid = _parked_row()
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_write_off_refuses_order_refund_kind(ledger, monkeypatch):
    """#3366: an order_refund row IS the owed leg — write-off would
    abandon a refund the sender is still owed."""
    _lock_state(monkeypatch, "reorged")
    sid = _insert(kind="order_refund", ref_id=-5)
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "locked"


def test_write_off_requires_proven_gone_lock(ledger, monkeypatch):
    """#3366: a still-sealed or unverifiable inbound lock means escrowed
    AIT is owed a refund — the abandon must refuse."""
    sid = _insert()
    for state in ("ok", "wait"):
        _lock_state(monkeypatch, state)
        rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
        assert rc == 1, state
        assert _by_id(sid)["status"] == "locked"


def test_write_off_refuses_missing_lock_anchor(ledger, monkeypatch):
    """#3366: no lock_tx_hash — the inbound lock cannot be proven gone."""
    _lock_state(monkeypatch, "reorged")
    sid = _insert(lock_tx_hash=None)
    rc = asyncio.run(admin._cmd_write_off(bridge_db, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "locked"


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


# --- redrive (#3365): dead-intent proof + fresh-intent recovery ------------


def _cfg_ns():
    return SimpleNamespace(escrow=SimpleNamespace(treasury_address=TREASURY, escrow_address="0x" + "55" * 20), seal_depth=3)


def _fake_drv(find=None):
    drv = SimpleNamespace()

    async def _find(cfg, nonce, to, amount, ref):
        return await find(cfg, nonce, to, amount, ref) if find else None

    drv._find_escrow_outflow = _find
    return drv


def _fake_sellmon(account_nonce):
    sellmon = SimpleNamespace()

    async def _view(address):
        return account_nonce, Decimal("10")

    sellmon._account_view = _view
    return sellmon


def _parked_blobless(**over):
    """needs_review_sweep with NO recorded intent — the pre-intent
    reorg/anchor refusal shape (#3365)."""
    sid = _insert(**over)
    bridge_db.update_exchange_settlement(sid, "needs_review_sweep", error="parked", expected_statuses={"locked"})
    return sid


def test_clear_escrow_intent_nulls_fields(ledger):
    sid = _parked_row()
    ok = bridge_db.update_exchange_settlement(
        sid, "settling", clear_escrow_intent=True, sweep_rebroadcasts=0, expected_statuses={"needs_review_sweep"}
    )
    assert ok
    row = _by_id(sid)
    assert row["escrow_out_nonce"] is None and row["escrow_out_tx"] is None
    assert row["sweep_rebroadcasts"] == 0
    with pytest.raises(ValueError):
        bridge_db.update_exchange_settlement(sid, "settling", clear_escrow_intent=True, escrow_out_nonce=3)


def test_redrive_consumed_nonce_clears_and_refreshes(ledger):
    """The audit repro: nonce consumed by a foreign tx + exhausted counter —
    redrive proves the intent dead, clears escrow_out_*, fresh budget."""
    sid = _parked_row()
    bridge_db.update_exchange_settlement(
        sid, "needs_review_sweep", sweep_rebroadcasts=20, expected_statuses={"needs_review_sweep"}
    )
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(8), _args(ref=sid, confirm=True)))
    assert rc == 0
    row = _by_id(sid)
    # #5013: the row goes back to the PRE-SWEEP status — writing the
    # in-flight status with a cleared intent self-blocked the sweep
    # serialization and head-of-line blocked every escrow payout.
    assert row["status"] == "released"
    assert row["escrow_out_nonce"] is None and row["escrow_out_tx"] is None
    assert row["sweep_rebroadcasts"] == 0
    assert "operator:redrive" in (row["error"] or "")


def test_redrive_refuses_live_blob_free_nonce(ledger):
    """Nonce still free + blob present — the old intent may still seal;
    requeue (same-nonce rebroadcast) is the exit, not a fresh sign."""
    sid = _parked_row()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(7), _args(ref=sid, confirm=True)))
    assert rc == 1
    row = _by_id(sid)
    assert row["status"] == "needs_review_sweep" and row["escrow_out_nonce"] == 7


def test_redrive_refuses_sealed_outflow(ledger):
    """A matching sealed outflow means the intent DID land — confirm-swept
    territory, never a fresh sign (double-pay)."""
    sid = _parked_row()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)

    async def _find(cfg, nonce, to, amount, ref):
        return {"tx_hash": "0x" + "77" * 32, "nonce": nonce}

    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(_find), _fake_sellmon(8), _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_redrive_blobless_order_refund(ledger):
    """Blob-less park on an order_refund row — refund lane inferred from
    kind, no chain probes needed (no recorded nonce)."""
    sid = _parked_blobless(kind="order_refund", ref_id=-9)
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(0), _args(ref=sid, confirm=True)))
    assert rc == 0
    row = _by_id(sid)
    assert row["status"] == "refund_pending"  # #5013: pre-sweep status, not the in-flight one


def test_redrive_blobless_settle_hash_lane(ledger):
    """Blob-less trade park with a recorded settle leg hash → settle lane."""
    sid = _insert()
    bridge_db.update_exchange_settlement(
        sid,
        "needs_review_sweep",
        settle_ait_tx_hash="0x" + "aa" * 32,
        eth_tx_hash="0x" + "ed" * 32,
        release_nonce=7,
        error="parked",
        expected_statuses={"locked"},
    )
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(0), _args(ref=sid, confirm=True)))
    assert rc == 0
    assert _by_id(sid)["status"] == "released"  # #5013


def test_redrive_blobless_requires_lane_assertion(ledger):
    """No blob, no settle hash — the lane is underdetermined; --lane is
    the operator's assertion."""
    sid = _parked_blobless()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(0), _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"

    rc = asyncio.run(
        admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(0), _args(ref=sid, lane="refund", confirm=True))
    )
    assert rc == 0
    assert _by_id(sid)["status"] == "refund_pending"  # #5013


def test_redrive_rejects_wrong_lane_on_order_refund(ledger):
    sid = _parked_blobless(kind="order_refund", ref_id=-10)
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(
        admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(0), _args(ref=sid, lane="settle", confirm=True))
    )
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_redrive_dry_run_writes_nothing(ledger):
    sid = _parked_row()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(admin._cmd_redrive(bridge_db, fake_mon, _fake_drv(), _fake_sellmon(8), _args(ref=sid)))
    assert rc == 0
    row = _by_id(sid)
    assert row["status"] == "needs_review_sweep" and row["escrow_out_nonce"] == 7


# --- #3369: prepay redrive / refund verbs ---------------------------------

PREPAY_TX = "0x" + "5a" * 32
PREPAY_NODE = "0x" + "66" * 20


def _prepay_deposit(tx_hash=PREPAY_TX, amount="0.5"):
    return bridge_db.insert_exchange_prepay_deposit(tx_hash, "0xfrom", Decimal(amount), PREPAY_NODE)


def _exchange_db_stub(tmp_path, credited_txs=()):
    """Minimal exchange.db stand-in: only the prepaid_deposits table the
    refund guard reads."""
    path = tmp_path / "exchange.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE prepaid_deposits (node_address TEXT, amount_eth TEXT, eth_tx_hash TEXT)")
    for tx in credited_txs:
        conn.execute("INSERT INTO prepaid_deposits VALUES ('n', '1', ?)", (tx,))
    conn.commit()
    conn.close()
    return str(path)


def _prepay_args(**kw):
    base = {"tx_hash": PREPAY_TX, "note": "operator note", "operator": "op", "confirm": False}
    base.update(kw)
    return SimpleNamespace(**base)


def test_prepay_redrive_dry_run_then_confirm(ledger):
    _prepay_deposit()
    bridge_db.insert_monitor_mark(f"credit:{PREPAY_TX}", detail=PREPAY_NODE, outcome="unattributable")
    rc = asyncio.run(admin._cmd_prepay_redrive(bridge_db, _prepay_args()))
    assert rc == 0
    assert bridge_db.monitor_mark(f"credit:{PREPAY_TX}") is not None
    rc = asyncio.run(admin._cmd_prepay_redrive(bridge_db, _prepay_args(confirm=True)))
    assert rc == 0
    assert bridge_db.monitor_mark(f"credit:{PREPAY_TX}") is None


def test_prepay_redrive_refuses_credited_and_missing_mark(ledger):
    _prepay_deposit()
    # No mark at all — the scan still sees the deposit; nothing to redrive.
    rc = asyncio.run(admin._cmd_prepay_redrive(bridge_db, _prepay_args(confirm=True)))
    assert rc == 0
    bridge_db.insert_monitor_mark(f"credit:{PREPAY_TX}", detail=PREPAY_NODE, outcome="credited")
    rc = asyncio.run(admin._cmd_prepay_redrive(bridge_db, _prepay_args(confirm=True)))
    assert rc == 1
    assert bridge_db.monitor_mark(f"credit:{PREPAY_TX}")["outcome"] == "credited"


def test_prepay_refund_marks_rejected_and_drops_reserve(ledger, tmp_path):
    _prepay_deposit()
    bridge_db.insert_monitor_mark(f"credit:{PREPAY_TX}", detail=PREPAY_NODE, outcome="unattributable")
    exdb = _exchange_db_stub(tmp_path)
    fake_mon = SimpleNamespace(_exchange_config=lambda: SimpleNamespace(exchange_db_path=exdb))
    rc = asyncio.run(admin._cmd_prepay_refund(bridge_db, fake_mon, _prepay_args()))
    assert rc == 0
    dep = bridge_db.get_deposit_by_tx_hash(PREPAY_TX)
    assert dep["status"] == "exchange_prepay"
    rc = asyncio.run(admin._cmd_prepay_refund(bridge_db, fake_mon, _prepay_args(confirm=True)))
    assert rc == 0
    dep = bridge_db.get_deposit_by_tx_hash(PREPAY_TX)
    assert dep["status"] == "rejected"
    assert bridge_db.get_exchange_prepay_eth_reserve() == Decimal(0)


def test_prepay_refund_refuses_when_exchange_credited(ledger, tmp_path):
    _prepay_deposit()
    # No monitor mark yet — but exchange.db already holds the credit.
    exdb_credited = _exchange_db_stub(tmp_path, credited_txs=[PREPAY_TX])
    fake_mon = SimpleNamespace(_exchange_config=lambda: SimpleNamespace(exchange_db_path=exdb_credited))
    rc = asyncio.run(admin._cmd_prepay_refund(bridge_db, fake_mon, _prepay_args(confirm=True)))
    assert rc == 1
    assert bridge_db.get_deposit_by_tx_hash(PREPAY_TX)["status"] == "exchange_prepay"


def test_prepay_refund_refuses_marked_credited(ledger, tmp_path):
    _prepay_deposit()
    bridge_db.insert_monitor_mark(f"credit:{PREPAY_TX}", detail=PREPAY_NODE, outcome="credited")
    exdb = _exchange_db_stub(tmp_path)
    fake_mon = SimpleNamespace(_exchange_config=lambda: SimpleNamespace(exchange_db_path=exdb))
    rc = asyncio.run(admin._cmd_prepay_refund(bridge_db, fake_mon, _prepay_args(confirm=True)))
    assert rc == 1
    assert bridge_db.get_deposit_by_tx_hash(PREPAY_TX)["status"] == "exchange_prepay"


def test_prepay_refund_refuses_unreadable_exchange_db(ledger):
    _prepay_deposit()
    fake_mon = SimpleNamespace(_exchange_config=lambda: (_ for _ in ()).throw(ValueError("no config")))
    rc = asyncio.run(admin._cmd_prepay_refund(bridge_db, fake_mon, _prepay_args(confirm=True)))
    assert rc == 1
    assert bridge_db.get_deposit_by_tx_hash(PREPAY_TX)["status"] == "exchange_prepay"


# --- #5014: redrive refund lane refused unless the ETH release is proven not sent ---


def _parked_with_release(**over):
    """A needs_review_sweep trade row carrying a recorded ETH release intent."""
    sid = _parked_row(**over)
    bridge_db.update_exchange_settlement(
        sid,
        "needs_review_sweep",
        eth_tx_hash="0x" + "ee" * 32,
        release_nonce=3,
        expected_statuses={"needs_review_sweep"},
    )
    return sid


def _fake_drv_verify(outcome: str):
    drv = _fake_drv()

    async def _verify(row):
        return outcome, "test"

    drv._verify_settlement_release_outcome = _verify
    return drv


def test_redrive_refund_refused_when_release_sent(ledger):
    """#5014: the ETH already left — accepting the refund would pay the
    seller twice (they keep the ETH and get the AIT back)."""
    sid = _parked_with_release()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(
        admin._cmd_redrive(
            bridge_db, fake_mon, _fake_drv_verify("sent"), _fake_sellmon(8), _args(ref=sid, lane="refund", confirm=True)
        )
    )
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_redrive_refund_refused_when_release_unknown(ledger):
    """Undecidable is not proof of absence — the refund must refuse."""
    sid = _parked_with_release()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(
        admin._cmd_redrive(
            bridge_db, fake_mon, _fake_drv_verify("unknown"), _fake_sellmon(8), _args(ref=sid, lane="refund", confirm=True)
        )
    )
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_redrive_refund_accepted_when_release_proven_not_sent(ledger):
    sid = _parked_with_release()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(
        admin._cmd_redrive(
            bridge_db, fake_mon, _fake_drv_verify("not_sent"), _fake_sellmon(8), _args(ref=sid, lane="refund", confirm=True)
        )
    )
    assert rc == 0
    assert _by_id(sid)["status"] == "refund_pending"


def test_redrive_settle_lane_not_blocked_by_release_guard(ledger):
    """The settle lane is the correct resolution when the ETH was paid —
    the guard only protects refund targets."""
    sid = _parked_with_release()
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)
    rc = asyncio.run(
        admin._cmd_redrive(
            bridge_db, fake_mon, _fake_drv_verify("sent"), _fake_sellmon(8), _args(ref=sid, lane="settle", confirm=True)
        )
    )
    assert rc == 0
    assert _by_id(sid)["status"] == "released"


def test_redrive_refund_without_release_intent_needs_no_proof(ledger):
    """No release was ever broadcast — nothing to check, the refund lane
    opens without an outcome verdict (order_refund parity)."""
    sid = _parked_blobless()  # no release intent: no eth facts, no sweep blob — the pre-release park
    fake_mon = SimpleNamespace(_exchange_config=_cfg_ns)

    async def _boom(row):  # pragma: no cover - must not be called
        raise AssertionError("verify must not run without a recorded release intent")

    drv = _fake_drv()
    drv._verify_settlement_release_outcome = _boom
    rc = asyncio.run(
        admin._cmd_redrive(bridge_db, fake_mon, drv, _fake_sellmon(8), _args(ref=sid, lane="refund", confirm=True))
    )
    assert rc == 0
    assert _by_id(sid)["status"] == "refund_pending"
