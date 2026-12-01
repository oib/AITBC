"""Pins for #3336 — ETH-release lanes are hub-only.

A follower whose env carries BRIDGE_ENABLED + the release key would
otherwise scan the shared chain and pay the same withdrawals/sell/
exchange releases again from its own per-host ledger. The withdraw
monitor gates at start/poll/loop; the sell and exchange lanes gate inside
their shared fail-closed ``*_config_status``.
"""

from __future__ import annotations

import pytest

from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge import sell_escrow_monitor as sellmon


class TestRoleHelper:
    @pytest.mark.parametrize("mode,expected", [("hub", True), ("follower", False), ("customer", False), (None, False)])
    def test_role_check(self, monkeypatch: pytest.MonkeyPatch, mode: str | None, expected: bool):
        if mode is None:
            monkeypatch.delenv("BLOCKCHAIN_MODE", raising=False)
        else:
            monkeypatch.setenv("BLOCKCHAIN_MODE", mode)
        assert wdm.release_lane_role_allows() is expected


class TestWithdrawLaneGate:
    @pytest.mark.asyncio
    async def test_poll_skips_on_follower(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")

        result = await wdm.poll_withdrawals_once()

        assert result["skipped"] is True
        assert "hub" in result["reason"]

    @pytest.mark.asyncio
    async def test_loop_returns_on_follower(self, monkeypatch: pytest.MonkeyPatch):
        """The loop must exit before _ensure_db — a follower never opens
        the ledger, let alone releases."""
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "11" * 20)
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")

        def _boom():
            raise AssertionError("_ensure_db must not run on a non-hub host")

        monkeypatch.setattr(wdm, "_ensure_db", _boom)
        await wdm.withdrawal_monitor_loop()  # returns, does not raise/hang

    def test_start_returns_none_on_follower(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")

        assert wdm.start_withdrawal_monitoring() is None

    @pytest.mark.asyncio
    async def test_start_runs_on_hub(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(wdm, "WITHDRAW_ENABLED", True)
        monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")

        async def _loop():
            await asyncio.sleep(3600)

        import asyncio

        monkeypatch.setattr(wdm, "withdrawal_monitor_loop", _loop)
        task = wdm.start_withdrawal_monitoring()
        assert task is not None
        task.cancel()


class TestSellExchangeGates:
    def _sell_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(sellmon, "_sell_config", lambda: None)

    def _exchange_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(esm, "_exchange_config", lambda: None)

    @pytest.mark.parametrize("lane", ["sell", "exchange"])
    def test_config_status_disabled_off_hub(self, monkeypatch: pytest.MonkeyPatch, lane: str):
        if lane == "sell":
            self._sell_ready(monkeypatch)
            status = sellmon.sell_config_status
        else:
            self._exchange_ready(monkeypatch)
            status = esm.exchange_config_status
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")

        enabled, reason = status()
        assert enabled is False
        assert "hub" in reason

    @pytest.mark.parametrize("lane", ["sell", "exchange"])
    def test_config_status_enabled_on_hub(self, monkeypatch: pytest.MonkeyPatch, lane: str):
        if lane == "sell":
            self._sell_ready(monkeypatch)
            status = sellmon.sell_config_status
        else:
            self._exchange_ready(monkeypatch)
            status = esm.exchange_config_status
        monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")

        enabled, reason = status()
        assert enabled is True
        assert reason == ""

    def test_config_error_still_reported_before_role(self, monkeypatch: pytest.MonkeyPatch):
        """A broken config reports its own error even off-hub — the role
        gate sits after validation so diagnostics stay accurate."""
        monkeypatch.setenv("SELL_ESCROW_ENABLED", "true")
        monkeypatch.setattr(wdm, "BRIDGE_ENABLED", True)

        def _bad():
            raise ValueError("CHAIN_ID missing")

        monkeypatch.setattr(sellmon, "_sell_config", _bad)
        monkeypatch.setenv("BLOCKCHAIN_MODE", "follower")

        enabled, reason = sellmon.sell_config_status()
        assert enabled is False
        assert "CHAIN_ID" in reason
