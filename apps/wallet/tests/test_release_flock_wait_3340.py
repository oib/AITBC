"""Pins for #3340 — bounded ETH-release flock wait + holder pid.

The cross-process flock wait in ``_eth_release_file_lock`` had no deadline
and warned once: a suspended or hung ``withdraw_admin`` holding it stalled
every ETH lane (withdraw, sell, exchange) behind ``ETH_RELEASE_NONCE_LOCK``.

Pins: the lock file records the holder pid; the wait alerts repeatedly
with the pid; expiry raises ``TimeoutError`` *before* any release intent is
persisted, so callers take their existing pre-intent retry path.
"""

from __future__ import annotations

import logging
import os
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    eth_release_lock_holder_pid,
    init_db,
    insert_withdrawal,
    release_eth_release_lock,
    try_eth_release_lock,
)

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
AIT_HASH = "0x" + "ab" * 32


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


class TestHolderPid:
    def test_acquire_records_pid(self, monitor_env):
        fd = try_eth_release_lock()
        assert fd is not None
        try:
            assert eth_release_lock_holder_pid() == os.getpid()
        finally:
            release_eth_release_lock(fd)

    def test_pid_readable_while_held_by_same_process(self, monitor_env):
        fd = try_eth_release_lock()
        assert fd is not None
        release_eth_release_lock(fd)
        # Advisory content survives release — waiters only read it while the
        # flock is contended, i.e. while a live holder owns it.
        assert eth_release_lock_holder_pid() == os.getpid()


class TestBoundedWait:
    @pytest.mark.asyncio
    async def test_timeout_raises_before_yield(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "try_eth_release_lock", lambda: None)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_POLL_SECONDS", 0.01)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(monitor_env, "eth_release_lock_holder_pid", lambda: 4242)

        with pytest.raises(TimeoutError, match="flock still held"):
            async with monitor_env._eth_release_file_lock():
                pass  # pragma: no cover - must never be reached

    @pytest.mark.asyncio
    async def test_alerts_repeat_with_holder_pid(self, monitor_env, monkeypatch, caplog):
        monkeypatch.setattr(monitor_env, "try_eth_release_lock", lambda: None)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_POLL_SECONDS", 0.01)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_WARN_AFTER_SECONDS", 0.02)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_ALERT_SECONDS", 0.03)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_WAIT_SECONDS", 0.15)
        monkeypatch.setattr(monitor_env, "eth_release_lock_holder_pid", lambda: 777)

        with caplog.at_level(logging.WARNING, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            with pytest.raises(TimeoutError):
                async with monitor_env._eth_release_file_lock():
                    pass  # pragma: no cover

        warnings = [r for r in caplog.records if "flock held" in r.getMessage()]
        # First alert at 0.02s, then repeats every 0.03s until the 0.15s
        # deadline — the old code warned exactly once.
        assert len(warnings) >= 3
        assert all("777" in r.getMessage() for r in warnings)

    @pytest.mark.asyncio
    async def test_acquires_when_lock_frees(self, monitor_env, monkeypatch):
        calls = {"n": 0}
        real_try = monitor_env.try_eth_release_lock

        def _flaky():
            calls["n"] += 1
            return None if calls["n"] < 3 else real_try()

        monkeypatch.setattr(monitor_env, "try_eth_release_lock", _flaky)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_POLL_SECONDS", 0.01)

        async with monitor_env._eth_release_file_lock():
            assert calls["n"] >= 3


class TestPreIntentRetry:
    @pytest.mark.asyncio
    async def test_release_timeout_leaves_row_pending(self, monitor_env, monkeypatch):
        """End-to-end: a contended flock times out before the intent write —
        the row stays 'pending' for the drain, never resolved as an outcome."""
        from wallet_app.bridge.bridge_db import get_withdrawal_by_ait_tx_hash

        insert_withdrawal(
            ait_tx_hash=AIT_HASH,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.001"),
        )

        monkeypatch.setattr(monitor_env, "try_eth_release_lock", lambda: None)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_POLL_SECONDS", 0.01)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(monitor_env, "_ETH_RELEASE_LOCK_WARN_AFTER_SECONDS", 99.0)
        monkeypatch.setattr(monitor_env, "eth_release_lock_holder_pid", lambda: 31337)
        monkeypatch.setattr(
            monitor_env,
            "_eth_balance",
            lambda a: _coro(Decimal("1.0")),
        )
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: _coro(1_000_000_000))
        monkeypatch.setattr(monitor_env, "_release_gas_limit", lambda *a: _coro(100_000))
        monkeypatch.setattr(monitor_env, "_pending_eth_reserve", lambda **k: Decimal("0"))

        # #5200: the first-release restore scan runs ahead of the flock in
        # the release path. This test is about the flock, not the scan —
        # but ETH_RPC_URL is localhost:0, which normalizes to port 80 and
        # on a real host answers with something — the scan then walks
        # whatever chain that is, slowly. Script a minimal empty chain so
        # the scan passes clean and fast in every era; the flock timeout
        # this test pins is unchanged.
        import time as _time

        async def _eth_rpc(method: str, params: list):
            if method == "eth_blockNumber":
                return hex(100)
            if method == "eth_getBlockByNumber":
                num = int(params[0], 16)
                return {"timestamp": hex(int(_time.time()) - (100 - num) * 12), "transactions": []}
            if method == "eth_getTransactionReceipt":
                return None
            raise AssertionError(f"unexpected eth_rpc call {method}")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _eth_rpc)

        with pytest.raises(TimeoutError):
            await monitor_env._release_eth_for_withdrawal(
                "withdrawal_x",
                AIT_HASH,
                "0x2222222222222222222222222222222222222222",
                Decimal("0.001"),
                expected_statuses={"pending"},
            )

        row = get_withdrawal_by_ait_tx_hash(AIT_HASH)
        assert row["status"] == "pending"
        assert not row["eth_tx_hash"]
        assert row["release_nonce"] is None


async def _coro(value):
    return value
