"""MINER-OFFER-PUBLISH-ENV-JITTER-1 (#4481): the offer-publish cycle is
env-tunable and jittered so a fleet restarted together does not fire in
lockstep, and the `aitbc market offer` CLI children are deprioritized
through nice(1).
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest

import production_miner


@pytest.fixture(autouse=True)
def _backends_up(monkeypatch):
    monkeypatch.setattr(production_miner, "_offer_backend_up", lambda service_type: True)


_ONE_OFFER = [
    {
        "service_type": "whisper",
        "model": "base",
        "price": "0.001",
        "unit": "per_minute",
        "description": "offer-a",
    },
]


@pytest.mark.unit
def test_offer_nice_prefix_defaults_to_ten(monkeypatch):
    monkeypatch.delenv("MINER_OFFER_NICE", raising=False)
    assert production_miner._offer_nice_prefix() == ["nice", "-n", "10"]


@pytest.mark.unit
def test_offer_nice_prefix_zero_disables(monkeypatch):
    monkeypatch.setenv("MINER_OFFER_NICE", "0")
    assert production_miner._offer_nice_prefix() == []


@pytest.mark.unit
def test_offer_nice_prefix_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("MINER_OFFER_NICE", "not-a-number")
    assert production_miner._offer_nice_prefix() == ["nice", "-n", "10"]


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_offer_child_runs_through_nice_by_default(mock_run, monkeypatch):
    """The CLI child's argv carries the nice(1) wrapper ahead of AITBC_CLI."""
    monkeypatch.delenv("MINER_OFFER_NICE", raising=False)
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", list(_ONE_OFFER))
    mock_run.return_value = Mock(returncode=0, stdout="identical active offer exists, skipping", stderr="")

    production_miner.publish_default_offers([])

    cmd = mock_run.call_args.args[0]
    assert cmd[:3] == ["nice", "-n", "10"]
    assert cmd[3] == production_miner.AITBC_CLI
    assert cmd[4] == "market"


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_offer_child_nice_zero_runs_cli_directly(mock_run, monkeypatch):
    monkeypatch.setenv("MINER_OFFER_NICE", "0")
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", list(_ONE_OFFER))
    mock_run.return_value = Mock(returncode=0, stdout="identical active offer exists, skipping", stderr="")

    production_miner.publish_default_offers([])

    cmd = mock_run.call_args.args[0]
    assert cmd[0] == production_miner.AITBC_CLI


@pytest.mark.unit
async def test_offer_publish_reschedule_carries_jitter(monkeypatch):
    """Decisive pin: with the uniform draw fixed at the jitter ceiling, the
    stored reschedule timestamp MUST be exactly current + jitter — reverting
    to a plain `= current_time` reschedule fails this pin (validator pin-gap,
    #4481)."""
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_INTERVAL", 100.0)
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_JITTER", 30.0)
    monkeypatch.setattr(production_miner.random, "uniform", lambda a, b: 30.0)
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda *a: None)
    monkeypatch.setattr(production_miner, "send_pool_hub_heartbeat", lambda *a: "ok")
    cycle = AsyncMock(return_value=True)
    monkeypatch.setattr(production_miner, "offer_publish_cycle", cycle)

    # current=1000, last fire at 899 -> 101s elapsed, the cycle is due.
    _, _, last_offer_publish = await production_miner._periodic_heartbeats(1000.0, 0.0, 0.0, 899.0, [])

    cycle.assert_awaited_once()
    assert last_offer_publish == 1030.0


@pytest.mark.unit
async def test_offer_publish_jittered_timestamp_suppresses_next_fire(monkeypatch):
    """Companion pin driven by the same deterministic draw: the jittered-
    forward timestamp is honored — 99s after it the cycle is NOT due, at
    exactly interval elapsed it fires again (boundary is >=)."""
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_INTERVAL", 100.0)
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_JITTER", 30.0)
    monkeypatch.setattr(production_miner.random, "uniform", lambda a, b: 30.0)
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda *a: None)
    monkeypatch.setattr(production_miner, "send_pool_hub_heartbeat", lambda *a: "ok")
    cycle = AsyncMock(return_value=True)
    monkeypatch.setattr(production_miner, "offer_publish_cycle", cycle)

    _, _, last = await production_miner._periodic_heartbeats(1000.0, 0.0, 0.0, 899.0, [])
    assert last == 1030.0

    cycle.reset_mock()
    await production_miner._periodic_heartbeats(1129.0, 0.0, 0.0, last, [])
    cycle.assert_not_awaited()

    _, _, last2 = await production_miner._periodic_heartbeats(1130.0, 0.0, 0.0, last, [])
    cycle.assert_awaited_once()
    assert last2 == 1160.0


@pytest.mark.unit
async def test_offer_publish_not_due_before_interval(monkeypatch):
    """A jittered-forward timestamp correctly suppresses the next fire
    until interval + jitter has elapsed."""
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_INTERVAL", 100.0)
    monkeypatch.setattr(production_miner, "OFFER_PUBLISH_JITTER", 30.0)
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda *a: None)
    monkeypatch.setattr(production_miner, "send_pool_hub_heartbeat", lambda *a: "ok")
    cycle = AsyncMock(return_value=True)
    monkeypatch.setattr(production_miner, "offer_publish_cycle", cycle)

    # last_offer_publish=1000 (jittered forward), current=1099 -> only 99s.
    await production_miner._periodic_heartbeats(1099.0, 0.0, 0.0, 1000.0, [])
    cycle.assert_not_awaited()


@pytest.mark.unit
def test_offer_interval_env_patterns_are_floats():
    """The env-derived scheduling knobs parse as positive floats."""
    assert isinstance(production_miner.OFFER_PUBLISH_INTERVAL, float)
    assert production_miner.OFFER_PUBLISH_INTERVAL > 0
    assert isinstance(production_miner.OFFER_PUBLISH_JITTER, float)
    assert production_miner.OFFER_PUBLISH_JITTER >= 0
    assert isinstance(production_miner.MARKET_GPU_REREGISTER_JITTER, float)
    assert production_miner.MARKET_GPU_REREGISTER_JITTER >= 0
