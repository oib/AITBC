"""Pins for AUDIT-WALLET-SELL-FRACTION-CAP-GROSS-BALANCE-RACE-1 (#3353).

Two defects in the shared-float release gates, both lanes:

1. ``BRIDGE_MAX_PAYOUT_FRACTION`` was computed against the GROSS ETH
   balance — float already committed to pending sell locks, exchange
   settlements, withdrawals and uncommitted prepaid backing still counted
   toward the cap, so a release could claim money other lanes owed.
   The cap now binds on AVAILABLE float (balance minus
   ``_pending_eth_reserve``).

2. The balance/reserve/min-reserve reads ran BEFORE
   ``ETH_RELEASE_NONCE_LOCK``/``_eth_release_file_lock`` across several
   awaits — a sibling lane (or an admin release-retry in another process)
   could pass on the same snapshot and together breach the min reserve.
   The gates now run inside the locks, serialized with the
   nonce→sign→persist→broadcast section.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_driver as esd
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_settlement,
    insert_sell_lock,
)

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
TEST_ESCROW = "0x" + "33" * 20
TEST_TREASURY = "0x" + "44" * 20
SHOP_ETH = "0x" + "55" * 20


@pytest.fixture
def float_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Bridge DB on tmp_path, ETH wallet stubbed, all chain RPC seams fake."""
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("AIT_SELL_ESCROW", TEST_ESCROW)
    monkeypatch.setenv("SELL_TREASURY_ADDRESS", TEST_TREASURY)
    monkeypatch.setenv("CHAIN_ID", "ait-testnet")
    monkeypatch.setenv("EXCHANGE_API_KEY", "test-key")
    # Absent exchange.db -> zero prepaid liability for the reserve sum.
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{tmp_path}/absent/exchange.db")
    monkeypatch.delenv("ETH_WITHDRAW_MIN_RESERVE", raising=False)
    monkeypatch.delenv("BRIDGE_MAX_PAYOUT_FRACTION", raising=False)

    monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setattr(wdm, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setattr(wdm, "BRIDGE_ADMIN_PRIVATE_KEY", "")
    monkeypatch.setattr(wdm, "ETH_WITHDRAW_GAS", "")

    async def _coro(value):
        return value

    state: dict[str, Any] = {
        "eth_balance": Decimal("0.1"),
        "eth_sends": [],
        "balance_calls": [],
    }

    async def _balance(_addr: str) -> Decimal:
        # Record lock state at read time — the #3353 pin asserts the
        # float gates run while the nonce lock is held.
        state["balance_calls"].append(wdm.ETH_RELEASE_NONCE_LOCK.locked())
        return state["eth_balance"]

    async def _broadcast(raw: str) -> str:
        state["eth_sends"].append(raw)
        return "0x" + "ee" * 32

    monkeypatch.setattr(wdm, "_eth_balance", _balance)
    monkeypatch.setattr(wdm, "_eth_gas_price", lambda: _coro(1_000_000_000))
    monkeypatch.setattr(wdm, "_release_gas_limit", lambda *_a: _coro(21_000))
    monkeypatch.setattr(wdm, "_eth_nonce", lambda _a: _coro(7))
    monkeypatch.setattr(wdm, "_broadcast_release_tx", _broadcast)

    # #5092: the first-release restore scan executes honestly against a
    # legitimately clean eth chain — no payments exist in these tests, so
    # empty blocks are the chain truth. The lock-horizon block fetch gets
    # the realistic timestamped default (the sell-harness pattern).
    from test_sell_escrow_monitor import _default_seal_block, _eth_rpc_stub

    state["receipts"] = {}
    state["nonces"] = {"latest": 0, "pending": 0}
    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc_stub(receipts=state["receipts"], nonces=state["nonces"], blocks={}))
    from wallet_app.bridge import sell_escrow_settlement as ses

    monkeypatch.setattr(ses, "_fetch_block_by_height", _default_seal_block)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _default_seal_block)

    async def _sealed_lock_tx(tx_hash: str):
        return {"tx_hash": tx_hash, "block_height": 900, "status": "confirmed"}

    monkeypatch.setattr(sellmon, "_fetch_tx_by_hash", _sealed_lock_tx)

    async def _mirror(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(esd, "_mirror_trade_state", _mirror)

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield state


def _sell_cfg() -> sellmon.SellConfig:
    return sellmon._sell_config()


def _exchange_cfg(tmp_path: Path) -> esm.ExchangeCfg:
    return esm.ExchangeCfg(
        escrow=_sell_cfg(),
        exchange_url="http://127.0.0.1:9",
        api_key="test-key",
        exchange_db_path=str(tmp_path / "exchange.db"),
        poll_interval=30,
        max_eth_per_tx=Decimal("0.05"),
        max_eth_per_day=Decimal("0.5"),
        release_deadline_seconds=86400,
        seal_depth=3,
        min_reserve_eth=Decimal("0.005"),
        max_payout_fraction=Decimal("0.5"),
    )


def _sell_lock(ait_tx_hash: str, eth_amount: Decimal, status: str = "locked") -> None:
    insert_sell_lock(
        ait_tx_hash=ait_tx_hash,
        shop_ait_address="0x" + "66" * 20,
        shop_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=eth_amount,
        status=status,
        locked_height=900,
    )


def _settlement(ref_id: int, eth_amount: Decimal, status: str = "locked") -> str:
    sid = insert_exchange_settlement(
        "trade",
        ref_id,
        seller_address="0x" + "77" * 20,
        seller_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=eth_amount,
        fee_ait=Decimal("0.05"),
        # #5092: the production shape since #2888 — the scan gate's horizon
        # anchor; rows without it are the legacy population, not these tests
        lock_tx_hash="0x" + "de" * 32,
    )
    assert sid is not None
    if status != "locked":
        from wallet_app.bridge.bridge_db import update_exchange_settlement

        assert update_exchange_settlement(sid, status, expected_statuses={"locked"})
    return sid


class TestFractionBindsOnAvailable:
    """Gross-balance sizing let a release claim float already committed to
    other lanes: balance 0.1 with 0.07 pending leaves 0.03 available, so a
    0.02 payout is over the 0.5 fraction of AVAILABLE (0.015) even though
    it sits under the gross cap (0.05). The min-reserve gate alone would
    have passed it (0.03 - 0.02 - gas >= 0.005) — only the fraction stops
    it."""

    @pytest.mark.asyncio
    async def test_sell_fraction_uses_available_not_gross(self, float_env):
        _sell_lock("0x" + "b1" * 32, Decimal("0.07"))  # the committed float
        target = "0x" + "b2" * 32
        _sell_lock(target, Decimal("0.02"))
        row = get_sell_lock_by_ait_tx_hash(target)

        await sellmon._release_eth_for_lock(_sell_cfg(), row, Decimal("0.02"))

        assert float_env["eth_sends"] == []
        fresh = get_sell_lock_by_ait_tx_hash(target)
        assert fresh["status"] == "queued_reserve"
        assert "available float" in str(fresh["error"])

    @pytest.mark.asyncio
    async def test_exchange_fraction_uses_available_not_gross(self, float_env, tmp_path):
        _settlement(101, Decimal("0.07"))  # the committed float
        _settlement(102, Decimal("0.02"))
        row = get_exchange_settlement("trade", 102)

        await esd._release_eth_for_settlement(_exchange_cfg(tmp_path), row)

        assert float_env["eth_sends"] == []
        fresh = get_exchange_settlement("trade", 102)
        assert fresh["status"] == "queued_reserve"
        assert "available float" in str(fresh["error"])

    @pytest.mark.asyncio
    async def test_fraction_of_available_still_releases_when_it_fits(self, float_env):
        """Guard against over-correction: with no competing reserve the
        same payout clears the available-fraction cap and releases."""
        target = "0x" + "b3" * 32
        _sell_lock(target, Decimal("0.02"))
        row = get_sell_lock_by_ait_tx_hash(target)

        await sellmon._release_eth_for_lock(_sell_cfg(), row, Decimal("0.02"))

        assert len(float_env["eth_sends"]) == 1
        assert get_sell_lock_by_ait_tx_hash(target)["status"] == "releasing"


class TestFloatGatesInsideNonceLock:
    """The balance read is the first shared-state probe inside the gated
    section — if it runs while ETH_RELEASE_NONCE_LOCK is held, every
    downstream gate (reserve, fraction, min-reserve, committed-since) and
    the persist+broadcast are serialized against sibling lanes."""

    @pytest.mark.asyncio
    async def test_sell_balance_read_happens_under_nonce_lock(self, float_env):
        target = "0x" + "c1" * 32
        _sell_lock(target, Decimal("0.02"))
        row = get_sell_lock_by_ait_tx_hash(target)

        await sellmon._release_eth_for_lock(_sell_cfg(), row, Decimal("0.02"))

        assert float_env["balance_calls"], "balance was never read"
        assert all(float_env["balance_calls"]), "balance read ran outside ETH_RELEASE_NONCE_LOCK"

    @pytest.mark.asyncio
    async def test_exchange_balance_read_happens_under_nonce_lock(self, float_env, tmp_path):
        _settlement(201, Decimal("0.02"))
        row = get_exchange_settlement("trade", 201)

        await esd._release_eth_for_settlement(_exchange_cfg(tmp_path), row)

        assert float_env["balance_calls"], "balance was never read"
        assert all(float_env["balance_calls"]), "balance read ran outside ETH_RELEASE_NONCE_LOCK"

    @pytest.mark.asyncio
    async def test_concurrent_lanes_serialize_on_one_float_snapshot(self, float_env, tmp_path):
        """Two lanes racing the same float: the second must observe the
        first's persisted intent inside the lock — never both pass on one
        pre-lock snapshot. The nonce lock is held for the whole
        check→sign→persist→broadcast section, so the loser's balance read
        can only run after the winner's 'releasing' write landed."""
        sell_hash = "0x" + "d1" * 32
        _sell_lock(sell_hash, Decimal("0.03"))
        _settlement(301, Decimal("0.03"))
        sell_row = get_sell_lock_by_ait_tx_hash(sell_hash)
        ex_row = get_exchange_settlement("trade", 301)

        import asyncio

        await asyncio.gather(
            sellmon._release_eth_for_lock(_sell_cfg(), sell_row, Decimal("0.03")),
            esd._release_eth_for_settlement(_exchange_cfg(tmp_path), ex_row),
        )

        # Both lanes drew on a 0.1 float with 0.03 each — every balance
        # read happened under the lock, so at most the serialized order
        # decided; neither may have read a pre-lock snapshot of the other.
        assert float_env["balance_calls"] and all(float_env["balance_calls"])
        statuses = {
            get_sell_lock_by_ait_tx_hash(sell_hash)["status"],
            get_exchange_settlement("trade", 301)["status"],
        }
        # Whatever the outcome, the ledger — not a stale snapshot — decided:
        # 'releasing' means broadcast, 'queued_reserve' means the gate saw
        # the committed float. No row may sit in a pre-release limbo.
        assert statuses <= {"releasing", "queued_reserve"}
