"""Pins for #3338 — withdrawal reserve set correctness.

- 'failed' rows (ETH proven unsent, AIT refund owed) hold no ETH reserve.
- 'awaiting_depth' rows carry a best-effort amount_eth estimate so the
  shared float reserve sees payouts that are about to come due.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    get_pending_withdrawals,
    get_withdrawal_by_ait_tx_hash,
    init_db,
    insert_withdrawal,
)

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"


@pytest.fixture
def monitor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("BRIDGE_ADMIN_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:0")

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        from wallet_app.bridge import bridge_withdraw_monitor as monitor

        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "ETH_WITHDRAW_GAS", "100000")
        yield monitor


def _seed(ait_tx_hash: str, *, status: str = "pending", amount_eth: str = "0.001") -> None:
    insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address="0x" + "11" * 20,
        eth_address="0x" + "22" * 20,
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=Decimal(amount_eth),
        status=status,
    )


async def _price(_gross):
    return {"amount_eth": Decimal("0.002"), "fee_ait": Decimal("0.05"), "net_ait": Decimal("9.95")}


class TestReserveStatusSet:
    def test_failed_row_dropped_from_pending_set(self, monitor_env):
        """A 'failed' row proved no ETH send — only the AIT refund remains."""
        _seed("0x" + "a" * 64, status="pending")
        _seed("0x" + "b" * 64, status="failed")
        _seed("0x" + "c" * 64, status="awaiting_depth")
        _seed("0x" + "d" * 64, status="completed")

        hashes = {w["ait_tx_hash"] for w in get_pending_withdrawals()}
        assert "0x" + "a" * 64 in hashes
        assert "0x" + "c" * 64 in hashes  # awaiting_depth reserves its estimate
        assert "0x" + "b" * 64 not in hashes  # failed: no ETH liability
        assert "0x" + "d" * 64 not in hashes

    def test_reserve_sums_awaiting_depth_estimate_not_failed(self, monitor_env):
        _seed("0x" + "a" * 64, status="pending", amount_eth="0.001")
        _seed("0x" + "b" * 64, status="failed", amount_eth="0.005")
        _seed("0x" + "c" * 64, status="awaiting_depth", amount_eth="0.002")

        reserve = monitor_env._pending_eth_reserve()
        assert reserve == Decimal("0.003")

    def test_reserve_excludes_the_row_being_released(self, monitor_env):
        _seed("0x" + "a" * 64, status="awaiting_depth", amount_eth="0.002")
        _seed("0x" + "b" * 64, status="pending", amount_eth="0.001")

        reserve = monitor_env._pending_eth_reserve(exclude_withdrawal="0x" + "a" * 64)
        assert reserve == Decimal("0.001")


class TestAwaitingDepthPricing:
    @pytest.mark.asyncio
    async def test_insert_stores_reserve_estimate(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        await monitor_env._insert_awaiting_depth(
            "0x" + "e" * 64,
            "0x" + "11" * 20,
            "0x" + "22" * 20,
            Decimal("10"),
            "sealed at height 1, head 100 — needs 3 confirmations",
            1,
            "0x" + "ab" * 32,
        )

        row = get_withdrawal_by_ait_tx_hash("0x" + "e" * 64)
        assert row is not None
        assert row["status"] == "awaiting_depth"
        assert Decimal(str(row["amount_eth"])) == Decimal("0.002")
        assert Decimal(str(row["fee_ait"])) == Decimal("0.05")
        assert Decimal(str(row["net_ait"])) == Decimal("9.95")

    @pytest.mark.asyncio
    async def test_insert_price_failure_still_records_row(self, monitor_env, monkeypatch):
        async def _no_price(_gross):
            return None

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _no_price)

        await monitor_env._insert_awaiting_depth(
            "0x" + "f" * 64,
            "0x" + "11" * 20,
            "0x" + "22" * 20,
            Decimal("10"),
            "sealed at height 1, head 100 — needs 3 confirmations",
            1,
            None,
        )

        row = get_withdrawal_by_ait_tx_hash("0x" + "f" * 64)
        assert row is not None
        assert row["status"] == "awaiting_depth"
        assert Decimal(str(row["amount_eth"])) == Decimal("0")
        assert Decimal(str(row["net_ait"])) == Decimal("10")

    @pytest.mark.asyncio
    async def test_process_withdrawal_shallow_row_is_priced(self, monitor_env, monkeypatch):
        """End-to-end: a tip-sealed withdraw lands 'awaiting_depth' with a
        reserve estimate instead of amount_eth=0."""
        monkeypatch.setattr(monitor_env, "MIN_AIT_WITHDRAW", Decimal("0.01"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_SEAL_DEPTH", 3)
        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        tx = {
            "tx_hash": "0x" + "1" * 64,
            "hash": "0x" + "1" * 64,
            "status": "confirmed",
            "sender": "0x" + "11" * 20,
            "from": "0x" + "11" * 20,
            "payload": {"eth_address": "0x" + "22" * 20},
            "value": 10**19,
            "block_height": 98,
            "block_hash": "0x" + "ab" * 32,
            "type": "BRIDGE_WITHDRAW",
        }

        outcome = await monitor_env._process_withdrawal(tx, head_height=100)

        assert outcome == "awaiting_depth"
        row = get_withdrawal_by_ait_tx_hash("0x" + "1" * 64)
        assert row is not None
        assert row["status"] == "awaiting_depth"
        assert Decimal(str(row["amount_eth"])) == Decimal("0.002")


class TestSupersededOrphanPriced:
    @pytest.mark.asyncio
    async def test_supersede_prices_reopened_row(self, monitor_env, monkeypatch):
        """#3326: an 'orphaned' row CAS'd back to 'awaiting_depth' held
        amount_eth=0 — the supersede path gives it the reserve estimate."""
        _seed("0x" + "2" * 64, status="orphaned", amount_eth="0")
        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        tx = {
            "tx_hash": "0x" + "2" * 64,
            "hash": "0x" + "2" * 64,
            "status": "confirmed",
            "block_height": 50,
            "block_hash": "0x" + "cd" * 32,
        }

        outcome = await monitor_env._supersede_orphaned_withdrawal(tx)

        assert outcome == "awaiting_depth"
        row = get_withdrawal_by_ait_tx_hash("0x" + "2" * 64)
        assert row is not None
        assert row["status"] == "awaiting_depth"
        assert Decimal(str(row["amount_eth"])) == Decimal("0.002")
