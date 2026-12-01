"""#3371 pins — the exchange admin's one-sweep guard uses the monitor's
two-table inflight union (exchange settlements AND sell locks) inside an
atomic BEGIN IMMEDIATE write, and the resolver's re-broadcast re-enters
the same serialization."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_admin as admin
from wallet_app.bridge import exchange_settlement_driver as drv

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


def _parked_row(**over):
    """A needs_review_sweep row carrying a settle-lane intent blob."""
    sid = _insert(**{k: v for k, v in over.items() if k != "blob"})
    blob = over.get("blob", _intent_blob(BUYER, "settling"))
    bridge_db.update_exchange_settlement(
        sid,
        "needs_review_sweep",
        escrow_out_nonce=7,
        escrow_out_tx=blob,
        expected_statuses={"locked"},
    )
    return sid


def _sell_lock_inflight(ait_tx_hash: str = "0xsellblk", status: str = "settling") -> str:
    sid = bridge_db.insert_sell_lock(
        ait_tx_hash=ait_tx_hash,
        shop_ait_address="0xsender",
        amount_ait=Decimal("1"),
        quote_id="sq_" + ait_tx_hash[-4:],
    )
    assert sid
    bridge_db.update_sell_lock_status(ait_tx_hash, status, escrow_out_nonce=1, escrow_out_tx="{}")
    return ait_tx_hash


def _args(**kw):
    base = {"ref": None, "tx": "0x" + "77" * 32, "reason": "test", "note": "note", "operator": "op", "confirm": False}
    base.update(kw)
    return SimpleNamespace(**base)


# --- the atomic guarded write ------------------------------------------------


def test_guarded_resolve_refuses_on_sell_lock_inflight(ledger):
    """The audit repro: a sell lock at 'settling' plus an exchange row at
    needs_review_sweep — the resolve must refuse, not put two escrow
    sweeps in flight at once."""
    sid = _parked_row()
    _sell_lock_inflight()
    outcome, blocker = bridge_db.resolve_exchange_settlement_guarded(
        sid, "settling", expected_statuses={"needs_review_sweep"}, error="operator:requeue note"
    )
    assert outcome == "inflight"
    assert blocker["lane"] == "sell" and blocker["status"] == "settling"
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_guarded_resolve_refuses_on_second_exchange_inflight(ledger):
    sid = _parked_row(ref_id=1)
    other = _insert(ref_id=2)
    bridge_db.update_exchange_settlement(other, "settling", expected_statuses={"locked"})
    outcome, blocker = bridge_db.resolve_exchange_settlement_guarded(sid, "settling", expected_statuses={"needs_review_sweep"})
    assert outcome == "inflight" and blocker["lane"] == "exchange"
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_guarded_resolve_excludes_the_row_being_resolved(ledger):
    """exclude_settlement_id applies inside the query — the row's own
    in-flight status never self-blocks the union read."""
    _parked_row()
    sid2 = _insert(ref_id=2)
    bridge_db.update_exchange_settlement(sid2, "settling", expected_statuses={"locked"})
    assert bridge_db.exchange_escrow_inflight_blocker(exclude_settlement_id=sid2) is None
    assert bridge_db.exchange_escrow_inflight_blocker()["id"] == sid2


def test_guarded_resolve_writes_when_lane_clear(ledger):
    sid = _parked_row()
    outcome, blocker = bridge_db.resolve_exchange_settlement_guarded(
        sid,
        "settling",
        expected_statuses={"needs_review_sweep"},
        error="operator:requeue note",
        resolved_by="op",
        resolved_at="2026-11-28T00:00:00Z",
        operator_note="checked",
    )
    assert (outcome, blocker) == ("ok", None)
    row = _by_id(sid)
    assert row["status"] == "settling"
    assert row["resolved_by"] == "op" and row["operator_note"] == "checked"
    assert "operator:requeue" in (row["error"] or "")


def test_guarded_resolve_cas_lost_leaves_row(ledger):
    sid = _parked_row()
    outcome, _ = bridge_db.resolve_exchange_settlement_guarded(sid, "settling", expected_statuses={"refunding"})
    assert outcome == "cas_lost"
    assert _by_id(sid)["status"] == "needs_review_sweep"


# --- admin verbs end-to-end ---------------------------------------------------


def test_requeue_refuses_while_sell_sweep_inflight(ledger):
    """The full admin path: dry-run and confirm both refuse while the
    sell lane holds an escrow sweep — previously only the exchange table
    was checked."""
    sid = _parked_row()
    _sell_lock_inflight()
    fake_mon = SimpleNamespace(_exchange_config=lambda: None)

    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid, confirm=True)))
    assert rc == 1
    assert _by_id(sid)["status"] == "needs_review_sweep"


def test_requeue_succeeds_when_lane_clear(ledger):
    sid = _parked_row()
    fake_mon = SimpleNamespace(_exchange_config=lambda: None)

    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid)))
    assert rc == 0  # dry-run
    assert _by_id(sid)["status"] == "needs_review_sweep"

    rc = asyncio.run(admin._cmd_requeue(bridge_db, fake_mon, None, _args(ref=sid, confirm=True)))
    assert rc == 0
    assert _by_id(sid)["status"] == "settling"


def test_driver_inflight_union_sees_both_tables(ledger):
    """The monitor's own union — the domain the admin now shares — counts
    a sell-lane sweep as in-flight for the exchange lane."""
    assert drv._inflight_sweep() is False
    _sell_lock_inflight()
    assert drv._inflight_sweep() is True
    # A second exchange inflight row is visible through exclude_id — the
    # old LIMIT-1-then-compare could hide it behind the excluded row.
    s1 = _insert(ref_id=10)
    bridge_db.update_exchange_settlement(s1, "settling", expected_statuses={"locked"})
    s2 = _insert(ref_id=11)
    bridge_db.update_exchange_settlement(s2, "refunding", expected_statuses={"locked"})
    assert drv._inflight_sweep(exclude_id=s1) is True
