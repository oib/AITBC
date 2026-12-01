"""#3355 AUDIT-WALLET-SELL-REBROADCAST-BUDGET-COUNTS-POLLS-1: the #3043
escrow re-broadcast budget counted polls, not chain advancements — a
~10 minute chain stall (20 polls at 30 s) escalated a healthy pending
sweep to needs_review_sweep.

``next_action``: count only against chain advancement. The row now
carries ``sweep_last_height`` — the high-water head observed against the
current intent — and ``sweep_rebroadcasts`` increments only when the
probe returns a head above it. A stalled chain leaves the mark untouched
so the budget survives the outage; a reorg (head < mark) counts nothing
and never lowers the mark, so re-mined heights cannot double-count.

Pins (both lanes — the sell lock resolver and the exchange settlement
driver share the budget):

- a stalled chain never increments the count and never escalates, no
  matter how many polls pass;
- once the chain advances again, counting resumes and the bound still
  escalates an unlandable blob;
- a reorg below the mark counts nothing;
- the mark itself persists and only moves forward.
"""

import json
import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_settlement,
    insert_sell_lock,
    update_exchange_settlement,
    update_sell_lock_status,
)

H = "0x" + "ab" * 32
BLOB = json.dumps({"type": "TRANSFER", "nonce": 5, "to": "0x" + "d" * 40})
TREASURY = "0x" + "33" * 40
ESCROW = "0x" + "bb" * 40
SHOP = "0x" + "44" * 40


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Throwaway bridge DB + chain-surface stubs; ``state["head"]`` is the
    operator-controlled chain height the stubbed ``_chain_height`` reads."""
    monkeypatch.setattr(bridge_db, "DB_PATH", str(tmp_path / "bridge.db"))
    init_db()
    monkeypatch.setenv("ESCROW_SWEEP_MAX_REBROADCASTS", "3")

    state = {"broadcasts": [], "head": 1000}

    async def _account_view(address: str):
        # Account nonce == intent nonce → the slot is still free.
        return 5, Decimal("1000")

    async def _broadcast(tx):
        state["broadcasts"].append(tx)
        return "0x" + "cc" * 32

    async def _chain_height() -> int:
        return state["head"]

    async def _no_outflow(*args, **kwargs):
        return None

    monkeypatch.setattr(sellmon, "_account_view", _account_view)
    monkeypatch.setattr(sellmon, "_broadcast_ait_tx", _broadcast)
    monkeypatch.setattr(sellmon, "_chain_height", _chain_height)
    monkeypatch.setattr(ses, "_find_escrow_outflow", _no_outflow)
    monkeypatch.setattr(esd, "_find_escrow_outflow", _no_outflow)
    return state


def _sell_cfg():
    return SimpleNamespace(escrow_address=ESCROW, treasury_address=TREASURY, sell_seal_depth=3)


def _exchange_cfg():
    return SimpleNamespace(
        escrow=SimpleNamespace(escrow_address=ESCROW, treasury_address=TREASURY),
        seal_depth=3,
    )


def _settling_sell_row(last_height: int | None = None) -> dict:
    insert_sell_lock(
        ait_tx_hash=H,
        shop_ait_address=SHOP,
        amount_ait=Decimal("10"),
        status="released",
        locked_height=900,
    )
    update_sell_lock_status(
        H,
        "settling",
        escrow_out_nonce=5,
        escrow_out_tx=BLOB,
        sweep_last_height=last_height,
        expected_statuses={"released"},
    )
    row = get_sell_lock_by_ait_tx_hash(H)
    assert row is not None
    return row


def _refunding_settlement(last_height: int | None = None) -> dict:
    sid = insert_exchange_settlement(
        "trade",
        42,
        buyer_address="0x" + "55" * 40,
        seller_address=SHOP,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
    )
    assert sid is not None
    update_exchange_settlement(
        sid,
        "refunding",
        escrow_out_nonce=5,
        escrow_out_tx=BLOB,
        sweep_last_height=last_height,
        expected_statuses={"locked"},
    )
    # #3379: pre-existing in-flight sweep — backdate before the
    # lock_tx_hash anchor so the legacy pass applies (same convention as
    # test_sweep_rebroadcast_budget_3043).
    conn = sqlite3.connect(bridge_db.DB_PATH)
    conn.execute("UPDATE exchange_settlements SET created_at = '2026-11-01 00:00:00' WHERE id = ?", (sid,))
    conn.commit()
    conn.close()
    row = get_exchange_settlement("trade", 42)
    assert row is not None
    return row


class TestSellLaneStall:
    @pytest.mark.asyncio
    async def test_stalled_chain_never_counts_nor_escalates(self, ledger):
        # Mark already observed at the stalled head — every poll below
        # sees the same head, so not one count may land.
        _settling_sell_row(last_height=1000)
        for _ in range(10):  # >> the 3-budget; the old code died at 3
            row = get_sell_lock_by_ait_tx_hash(H)
            await ses._resolve_escrow_sweep(_sell_cfg(), row)
        fresh = get_sell_lock_by_ait_tx_hash(H)
        assert fresh["status"] == "settling"
        assert fresh["sweep_rebroadcasts"] == 0
        assert fresh["sweep_last_height"] == 1000
        assert len(ledger["broadcasts"]) == 10  # still re-broadcasting — dedup'd, harmless

    @pytest.mark.asyncio
    async def test_advancing_chain_counts_and_still_bounds(self, ledger):
        _settling_sell_row(last_height=1000)
        for head, expected in ((1001, 1), (1002, 2), (1003, 3)):
            ledger["head"] = head
            row = get_sell_lock_by_ait_tx_hash(H)
            await ses._resolve_escrow_sweep(_sell_cfg(), row)
            fresh = get_sell_lock_by_ait_tx_hash(H)
            assert fresh["sweep_rebroadcasts"] == expected
            assert fresh["sweep_last_height"] == head
        # Budget spent — next advancing poll escalates, no broadcast.
        ledger["head"] = 1004
        row = get_sell_lock_by_ait_tx_hash(H)
        await ses._resolve_escrow_sweep(_sell_cfg(), row)
        fresh = get_sell_lock_by_ait_tx_hash(H)
        assert fresh["status"] == "needs_review_sweep"
        assert len(ledger["broadcasts"]) == 3

    @pytest.mark.asyncio
    async def test_reorg_below_mark_counts_nothing(self, ledger):
        _settling_sell_row(last_height=1000)
        ledger["head"] = 995  # reorged below the mark
        for _ in range(3):
            row = get_sell_lock_by_ait_tx_hash(H)
            await ses._resolve_escrow_sweep(_sell_cfg(), row)
        fresh = get_sell_lock_by_ait_tx_hash(H)
        assert fresh["sweep_rebroadcasts"] == 0
        assert fresh["sweep_last_height"] == 1000  # mark never lowered
        # Recovery to already-counted heights does not double-count…
        ledger["head"] = 1000
        row = get_sell_lock_by_ait_tx_hash(H)
        await ses._resolve_escrow_sweep(_sell_cfg(), row)
        assert get_sell_lock_by_ait_tx_hash(H)["sweep_rebroadcasts"] == 0
        # …only genuinely new heights count.
        ledger["head"] = 1001
        row = get_sell_lock_by_ait_tx_hash(H)
        await ses._resolve_escrow_sweep(_sell_cfg(), row)
        assert get_sell_lock_by_ait_tx_hash(H)["sweep_rebroadcasts"] == 1

    @pytest.mark.asyncio
    async def test_first_observation_baselines_then_counts(self, ledger):
        # No mark yet (fresh intent / pre-#3355 row): the first resolve
        # only records the head — the count starts at the NEXT
        # advancement, so heights gained before the first observation
        # are forgiven.
        _settling_sell_row()
        row = get_sell_lock_by_ait_tx_hash(H)
        await ses._resolve_escrow_sweep(_sell_cfg(), row)
        fresh = get_sell_lock_by_ait_tx_hash(H)
        assert fresh["sweep_last_height"] == 1000
        assert fresh["sweep_rebroadcasts"] == 0
        ledger["head"] = 1001
        row = get_sell_lock_by_ait_tx_hash(H)
        await ses._resolve_escrow_sweep(_sell_cfg(), row)
        assert get_sell_lock_by_ait_tx_hash(H)["sweep_rebroadcasts"] == 1


class TestExchangeLaneStall:
    @pytest.mark.asyncio
    async def test_stalled_chain_never_counts_nor_escalates(self, ledger):
        _refunding_settlement(last_height=1000)
        for _ in range(10):
            row = get_exchange_settlement("trade", 42)
            await esd._resolve_sweep(_exchange_cfg(), row)
        fresh = get_exchange_settlement("trade", 42)
        assert fresh["status"] == "refunding"
        assert fresh["sweep_rebroadcasts"] == 0
        assert fresh["sweep_last_height"] == 1000
        assert len(ledger["broadcasts"]) == 10

    @pytest.mark.asyncio
    async def test_advancing_chain_counts_and_still_bounds(self, ledger):
        _refunding_settlement(last_height=1000)
        for head, expected in ((1001, 1), (1002, 2), (1003, 3)):
            ledger["head"] = head
            row = get_exchange_settlement("trade", 42)
            await esd._resolve_sweep(_exchange_cfg(), row)
            fresh = get_exchange_settlement("trade", 42)
            assert fresh["sweep_rebroadcasts"] == expected
            assert fresh["sweep_last_height"] == head
        ledger["head"] = 1004
        row = get_exchange_settlement("trade", 42)
        await esd._resolve_sweep(_exchange_cfg(), row)
        fresh = get_exchange_settlement("trade", 42)
        assert fresh["status"] == "needs_review_sweep"
        assert len(ledger["broadcasts"]) == 3
