"""AUDIT-MINER pins: #3681 production_miner must exit non-zero when init
fails or the main loop dies — ``Restart=on-failure`` never fires on a
status-0 exit, so a coordinator outage at boot left the miner dead forever.
"""

import asyncio

import production_miner as pm
import pytest


@pytest.mark.unit
def test_main_returns_1_when_initialize_fails(monkeypatch):
    """Coordinator unreachable / registration failure at boot → exit 1."""

    async def no_init():
        return None

    monkeypatch.setattr(pm, "_initialize", no_init)
    assert asyncio.run(pm.main()) == 1


@pytest.mark.unit
def test_main_returns_1_on_loop_error(monkeypatch):
    """A fatal _OPS_ERRORS inside the loop → exit 1, not a silent 0."""

    async def ok_init():
        return (["llama3.2:latest"], 1)

    def boom():
        raise RuntimeError("coordinator exploded")

    monkeypatch.setattr(pm, "_initialize", ok_init)
    monkeypatch.setattr(pm, "get_available_models", boom)
    assert asyncio.run(pm.main()) == 1


@pytest.mark.unit
def test_main_returns_0_on_keyboardinterrupt(monkeypatch):
    """Clean shutdown stays status 0 — on-failure must not restart it."""

    async def ok_init():
        return (["llama3.2:latest"], 1)

    async def fake_sleep(_seconds):
        raise KeyboardInterrupt

    async def fake_hb(*_a, **_k):
        return (0.0, 0.0, 0.0)

    monkeypatch.setattr(pm, "_initialize", ok_init)
    monkeypatch.setattr(pm, "get_available_models", lambda: ["llama3.2:latest"])
    monkeypatch.setattr(pm, "_periodic_heartbeats", fake_hb)
    monkeypatch.setattr(pm.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pm, "AGENT_EXECUTOR_ENABLED", False)
    monkeypatch.setattr(pm, "IPFS_PIN_SWEEP_INTERVAL", 999999.0)
    monkeypatch.setattr(pm, "MARKET_GPU_REREGISTER_INTERVAL", 999999.0)
    monkeypatch.setattr(pm, "_poll_and_dispatch", lambda *a, **k: None)
    assert asyncio.run(pm.main()) == 0


@pytest.mark.unit
def test_entrypoint_exits_with_main_status():
    """``__main__`` must propagate main()'s code via sys.exit."""
    import inspect

    src = inspect.getsource(pm)
    assert "sys.exit(asyncio.run(main()))" in src
