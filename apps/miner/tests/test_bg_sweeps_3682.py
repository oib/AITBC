"""AUDIT-MINER pins: #3682 the ipfs-pin and agent-executor sweeps must run as
single-flight background tasks — awaiting them inline let a long sweep stall
heartbeats and job polls for minutes.

Pre-fix: ``await _ipfs_sweep()`` / ``await _agent_executor_sweep()`` inside
the main loop blocked every heartbeat and poll for the sweep's whole
duration.
"""

import asyncio

import production_miner as pm
import pytest


@pytest.mark.unit
def test_slow_sweep_does_not_block_main_loop_ticks(monkeypatch):
    """While a sweep is in flight the 1s loop tick keeps firing."""
    real_sleep = asyncio.sleep
    ticks: list[int] = []
    marks: list[tuple[str, int]] = []

    async def ok_init():
        return (["llama3.2:latest"], 1)

    async def slow_sweep():
        marks.append(("sweep-start", len(ticks)))
        # Yield repeatedly: each yield lets the main loop's sleep(0) tick
        # run once. An inline-awaited sweep freezes the tick count at the
        # start mark; a background task lets it advance.
        for _ in range(20):
            await real_sleep(0)
        marks.append(("sweep-end", len(ticks)))

    async def fake_sleep(_seconds):
        ticks.append(1)
        if len(ticks) >= 200:
            raise KeyboardInterrupt
        await real_sleep(0)

    async def fake_hb(*_a, **_k):
        return (0.0, 0.0, 0.0)

    monkeypatch.setattr(pm, "_initialize", ok_init)
    monkeypatch.setattr(pm, "get_available_models", lambda: ["llama3.2:latest"])
    monkeypatch.setattr(pm, "_periodic_heartbeats", fake_hb)
    monkeypatch.setattr(pm, "_ipfs_sweep", slow_sweep)
    monkeypatch.setattr(pm, "_agent_executor_sweep", slow_sweep)
    monkeypatch.setattr(pm.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pm, "AGENT_EXECUTOR_ENABLED", True)
    monkeypatch.setattr(pm, "IPFS_PIN_SWEEP_INTERVAL", 0.0)
    monkeypatch.setattr(pm, "AGENT_EXECUTOR_SWEEP_INTERVAL", 0.0)
    monkeypatch.setattr(pm, "MARKET_GPU_REREGISTER_INTERVAL", 999999.0)
    monkeypatch.setattr(pm, "_poll_and_dispatch", lambda *a, **k: None)
    getattr(pm, "_BG_SWEEP_TASKS", {}).clear()

    asyncio.run(pm.main())

    start = next(t for name, t in marks if name == "sweep-start")
    end = next(t for name, t in marks if name == "sweep-end")
    assert end - start >= 3, f"only {end - start} loop ticks elapsed during the sweep — it blocked the main loop"


@pytest.mark.unit
def test_schedule_sweep_is_single_flight():
    """A second tick while a sweep runs does not start a duplicate."""

    async def work():
        await asyncio.sleep(0.01)

    getattr(pm, "_BG_SWEEP_TASKS", {}).clear()
    if not hasattr(pm, "_schedule_sweep"):
        pytest.skip("pre-#3682 code has no background sweep scheduler")
    asyncio.run(_schedule_and_check(work))


async def _schedule_and_check(work):
    pm._schedule_sweep("t", work)
    first = pm._BG_SWEEP_TASKS["t"]
    pm._schedule_sweep("t", work)  # in-flight → must not replace
    assert pm._BG_SWEEP_TASKS["t"] is first
    await first
    pm._schedule_sweep("t", work)  # done → may schedule again
    second = pm._BG_SWEEP_TASKS["t"]
    assert second is not first
    await second
