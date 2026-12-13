"""Pins for HERMES-AGENT-NOT-READY-1 (#4610).

Startup discovery probes are subprocess calls with second-scale timeouts.
On node2's 13 Dec cold boot every probe timed out under IO contention, the
service logged "no python interpreter with hermes_cli found", and
``ready:false`` persisted until a manual restart nine hours later — the
discovery ran exactly once in ``lifespan``. These tests pin the retry loop:
missing pieces are re-probed until found, a complete discovery stops the
loop, and shutdown cancels it cleanly.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

_APP_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_4610", _APP_DIR / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_4610"] = hermes
_spec.loader.exec_module(hermes)


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hermes, "_DISCOVERY_RETRY_SECONDS", 0.01)
    yield


async def _run_briefly(coro, seconds: float = 0.15):
    task = asyncio.create_task(coro)
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_rediscover_fills_missing_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """The boot case: binary found, python probe timed out — the loop must
    keep probing until an interpreter verifies, then stop."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", "/usr/local/bin/hermes")
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", None)
    monkeypatch.setattr(hermes, "_HERMES_VERSION", "Hermes Agent v1")
    probes = {"n": 0}

    async def fake_discover() -> str | None:
        probes["n"] += 1
        return "/venv/bin/python3" if probes["n"] >= 3 else None

    monkeypatch.setattr(hermes, "_discover_python", fake_discover)
    await _run_briefly(hermes._rediscover_hermes())
    assert hermes._HERMES_PYTHON == "/venv/bin/python3"
    assert probes["n"] >= 3


async def test_rediscover_finds_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Binary absent at startup (PATH not yet populated) is retried too."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", None)
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", None)
    monkeypatch.setattr(hermes, "_HERMES_VERSION", None)
    finds = {"n": 0}

    def fake_find() -> str | None:
        finds["n"] += 1
        return "/usr/local/bin/hermes" if finds["n"] >= 2 else None

    async def fake_version() -> str:
        return "v9"

    async def fake_python() -> str:
        return "/venv/bin/python3"

    monkeypatch.setattr(hermes, "_find_hermes", fake_find)
    monkeypatch.setattr(hermes, "_discover_version", fake_version)
    monkeypatch.setattr(hermes, "_discover_python", fake_python)
    await _run_briefly(hermes._rediscover_hermes())
    assert hermes._HERMES_PATH == "/usr/local/bin/hermes"
    assert hermes._HERMES_PYTHON == "/venv/bin/python3"
    assert hermes._HERMES_VERSION == "v9"


async def test_rediscover_returns_when_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fully discovered service exits the loop immediately — no probe
    churn on a healthy node."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", "/usr/local/bin/hermes")
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", "/venv/bin/python3")
    monkeypatch.setattr(hermes, "_HERMES_VERSION", "v1")

    def boom(*a, **k):
        raise AssertionError("discovery must not re-probe a complete service")

    monkeypatch.setattr(hermes, "_find_hermes", boom)
    monkeypatch.setattr(hermes, "_discover_python", boom)
    await asyncio.wait_for(hermes._rediscover_hermes(), timeout=1)
