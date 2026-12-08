"""Pins for AUDIT-WALLET-SELL-MONITOR-EXITS-ON-STARTUP-KEY-ERROR-1 (#3350).

``sell_monitor_loop`` used to log one ERROR and ``return`` when config or
the escrow key slot failed at startup — the task ended cleanly while
``/v1/bridge/sell/quote`` kept issuing quotes and config-status reported
enabled, so shops locked AIT that nothing would release or refund until a
service restart.

The fix: startup validation retries with exponential backoff (the same
conditions ``poll_sells_once`` already skips softly on), the loop
publishes tri-state liveness (``alive``: None = never ran, True =
running, False = exited) plus ``last_poll_at`` through
``sell_monitor_liveness()``, ``sell_status_document`` reports it, and
``_sell_gate`` refuses quotes only on a proven-dead monitor (explicit
False — unknown is not dead, preserving tests/CLI probes).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_routes_sell import _sell_gate


@pytest.fixture
def monitor_env(monkeypatch: pytest.MonkeyPatch):
    """Loop-level stubs: enabled config, instant sleeps, no DB."""
    state = {"key_calls": 0, "poll_calls": 0, "key_errors": []}
    # poll_interval=1: the loop sleeps 1s between polls — a real await point
    # so task.cancel() lands. (0 would spin with no suspension.)
    cfg = SimpleNamespace(escrow_address="0x" + "aa" * 20, poll_interval=1)

    def _key(_cfg):
        state["key_calls"] += 1
        if state["key_errors"]:
            return state["key_errors"].pop(0)
        return None

    async def _poll(dedup=None):
        state["poll_calls"] += 1
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": False}

    monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
    monkeypatch.setattr(sellmon, "_sell_config", lambda: cfg)
    monkeypatch.setattr(sellmon, "_validate_escrow_key", _key)
    monkeypatch.setattr(sellmon, "poll_sells_once", _poll)
    monkeypatch.setattr(sellmon, "_ensure_db", lambda: None)
    # Instant retry backoff — asyncio.sleep itself stays real so the test's
    # own sleeps still yield.
    monkeypatch.setattr(sellmon, "_SELL_STARTUP_RETRY_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(sellmon, "_SELL_STARTUP_RETRY_MAX_SECONDS", 0.0)
    sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})
    yield state
    sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})


class TestStartupRetry:
    @pytest.mark.asyncio
    async def test_key_error_retries_until_healed(self, monitor_env):
        """Two transient key-slot failures, then success — the loop must
        retry validation instead of exiting, then poll normally."""
        monitor_env["key_errors"] = ["key slot unreadable", "key slot unreadable"]
        task = asyncio.create_task(sellmon.sell_monitor_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert monitor_env["key_calls"] >= 3
        assert monitor_env["poll_calls"] >= 1
        assert sellmon.sell_monitor_liveness()["alive"] is False
        assert sellmon.sell_monitor_liveness()["last_poll_at"] is not None

    @pytest.mark.asyncio
    async def test_config_error_retries(self, monitor_env, monkeypatch):
        """A _sell_config ValueError also retries — env is static in
        production but the retry contract covers it."""
        calls = {"n": 0}

        def _flaky_config():
            calls["n"] += 1
            if calls["n"] < 2:
                raise ValueError("transient config parse")
            return SimpleNamespace(escrow_address="0x" + "aa" * 20, poll_interval=1)

        monkeypatch.setattr(sellmon, "_sell_config", _flaky_config)
        task = asyncio.create_task(sellmon.sell_monitor_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls["n"] >= 2
        assert monitor_env["poll_calls"] >= 1

    @pytest.mark.asyncio
    async def test_disabled_feature_returns_without_retry(self, monitor_env, monkeypatch):
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (False, "sell escrow disabled"))
        await asyncio.wait_for(sellmon.sell_monitor_loop(), timeout=5)
        assert monitor_env["key_calls"] == 0
        assert sellmon.sell_monitor_liveness()["alive"] is False

    @pytest.mark.asyncio
    async def test_alive_flag_lifecycle(self, monitor_env, monkeypatch):
        """alive is True while the loop runs and False after exit — the
        tri-state the gate and status document read."""
        seen = []

        async def _poll(dedup=None):
            seen.append(sellmon.sell_monitor_liveness()["alive"])
            if len(seen) >= 2:
                raise asyncio.CancelledError
            return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": False}

        monkeypatch.setattr(sellmon, "poll_sells_once", _poll)

        # Instant sleeps are safe here: the loop is awaited directly and
        # _poll raises CancelledError itself — no external timing needed.
        async def _instant(_s: float) -> None:
            return None

        monkeypatch.setattr(asyncio, "sleep", _instant)
        with pytest.raises(asyncio.CancelledError):
            await sellmon.sell_monitor_loop()
        assert seen == [True, True]
        assert sellmon.sell_monitor_liveness()["alive"] is False


class TestQuoteGateLiveness:
    def test_dead_monitor_refuses_quotes(self, monkeypatch):
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        sellmon._sell_monitor_state.update({"alive": False, "last_poll_at": None})
        try:
            with pytest.raises(HTTPException) as exc:
                _sell_gate()
            assert exc.value.status_code == 503
            assert "not running" in exc.value.detail
        finally:
            sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})

    def test_unknown_liveness_does_not_refuse(self, monkeypatch):
        """alive=None (loop never ran — tests, CLI probes) is unknown, not
        proven dead: the gate must not refuse on it."""
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})
        _sell_gate()  # no raise

    def test_running_monitor_passes(self, monkeypatch):
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        sellmon._sell_monitor_state.update({"alive": True, "last_poll_at": "2026-01-01T00:00:00+00:00"})
        try:
            _sell_gate()
        finally:
            sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})


class TestStatusDocument:
    def test_document_reports_monitor_liveness(self, monkeypatch):
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        monkeypatch.setattr(
            sellmon,
            "_sell_config",
            lambda: (_ for _ in ()).throw(ValueError("no config")),
        )
        sellmon._sell_monitor_state.update({"alive": False, "last_poll_at": "2026-01-01T00:00:00+00:00"})
        try:
            doc = sellmon.sell_status_document()
        finally:
            sellmon._sell_monitor_state.update({"alive": None, "last_poll_at": None})
        assert doc["monitor"]["alive"] is False
        assert doc["monitor"]["last_poll_at"] == "2026-01-01T00:00:00+00:00"
