"""#3118: transient coordinator registration failures must retry with backoff.

Before the fix, ``_initialize`` called ``register_miner()`` exactly once; a
single 502 during a coordinator restart window returned ``None`` and the
process exited. systemd ``Restart=on-failure`` then rate-limited after a few
quick crashes and the fleet's only GPU provider lane stayed down until manual
intervention. ``register_miner_with_retry`` rides out the window inside the
process and only gives up after ``MINER_REGISTER_TIMEOUT_SECONDS``.
"""

import asyncio
from unittest.mock import patch

import production_miner as pm
import pytest


def _instant_sleep_recorder(delays):
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        delays.append(seconds)
        await real_sleep(0)

    return fake_sleep


@pytest.mark.asyncio
async def test_registration_retries_transient_failures_then_succeeds(monkeypatch):
    """Two failed attempts followed by success return the token — the miner
    survives a coordinator restart window instead of exiting."""
    delays = []
    monkeypatch.setattr(pm.asyncio, "sleep", _instant_sleep_recorder(delays))

    outcomes = [None, None, "tok-123"]
    with patch.object(pm, "register_miner", side_effect=outcomes):
        token = await pm.register_miner_with_retry()

    assert token == "tok-123"
    assert len(delays) == 2
    assert all(d > 0 for d in delays)


@pytest.mark.asyncio
async def test_registration_first_attempt_success_no_sleep(monkeypatch):
    delays = []
    monkeypatch.setattr(pm.asyncio, "sleep", _instant_sleep_recorder(delays))
    with patch.object(pm, "register_miner", return_value="tok"):
        assert await pm.register_miner_with_retry() == "tok"
    assert delays == []


@pytest.mark.asyncio
async def test_registration_budget_exhaustion_returns_none(monkeypatch):
    """A sustained outage still fails — once, after the budget, not in a
    quick crash loop that trips the systemd rate limiter."""
    monkeypatch.setattr(pm.asyncio, "sleep", _instant_sleep_recorder([]))
    monkeypatch.setattr(pm, "MINER_REGISTER_TIMEOUT_SECONDS", 0.0)
    calls = []

    def always_fail():
        calls.append(1)
        return None

    with patch.object(pm, "register_miner", side_effect=always_fail):
        assert await pm.register_miner_with_retry() is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_registration_gives_up_mid_loop_when_budget_spent(monkeypatch):
    """With a tiny budget the loop exits after the first post-attempt check
    rather than hanging on further backoff sleeps."""
    monkeypatch.setattr(pm.asyncio, "sleep", _instant_sleep_recorder([]))
    monkeypatch.setattr(pm, "MINER_REGISTER_TIMEOUT_SECONDS", 0.001)
    calls = []

    def always_fail():
        calls.append(1)
        return None

    with patch.object(pm, "register_miner", side_effect=always_fail):
        assert await pm.register_miner_with_retry() is None
    assert len(calls) >= 1
