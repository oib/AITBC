"""Pins for AUDIT-HE-OVER-CAP-RUNS-QUEUE-UNBOUNDED-1 (#3776).

Runs above HERMES_RUN_MAX_CONCURRENT used to wait on the semaphore
forever — unlimited requests piled up as waiters, each holding a parsed
request. Desired behaviour: a bounded queue wait answering 503 with
Retry-After, and normal admission/release when a slot is free.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path


_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3776", _MAIN_PATH)
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3776"] = hermes
_spec.loader.exec_module(hermes)


def test_over_cap_run_gets_503_with_retry_after(monkeypatch):
    monkeypatch.setattr(hermes, "_HERMES_RUN_QUEUE_TIMEOUT", 0.2)

    async def scenario():
        # Occupy every run slot.
        for _ in range(hermes._HERMES_RUN_MAX_CONCURRENT):  # noqa: SLF001
            await hermes._run_semaphore.acquire()  # noqa: SLF001
        try:
            await hermes.run_hermes(hermes.HermesRunRequest(prompt="x"), None)
            return None
        # assert on the type below
        except Exception as exc:  # noqa: BLE001
            return exc
        finally:
            for _ in range(hermes._HERMES_RUN_MAX_CONCURRENT):  # noqa: SLF001
                hermes._run_semaphore.release()  # noqa: SLF001

    exc = asyncio.run(scenario())
    from fastapi import HTTPException

    assert isinstance(exc, HTTPException), f"expected HTTPException, got {exc!r}"
    assert exc.status_code == 503
    assert exc.headers and "Retry-After" in exc.headers


def test_free_slot_runs_and_releases(monkeypatch):
    """A slot being free still admits the run and releases it afterwards."""
    ran = []

    async def fake_inner(request, raw_request=None, provider_address=None):
        ran.append(True)
        return {"status": "completed"}

    monkeypatch.setattr(hermes, "_run_hermes_inner", fake_inner)
    out = asyncio.run(hermes.run_hermes(hermes.HermesRunRequest(prompt="x"), None))
    assert out == {"status": "completed"}
    assert ran == [True]
    # Slot was released — semaphore back at full capacity.
    assert hermes._run_semaphore._value == hermes._HERMES_RUN_MAX_CONCURRENT  # noqa: SLF001


def test_queue_timeout_is_bounded_and_configurable():
    """Source pin: bounded wait_for + 503 + Retry-After, env-tunable."""
    src = _MAIN_PATH.read_text()
    assert "HERMES_RUN_QUEUE_TIMEOUT" in src
    assert "asyncio.wait_for(_run_semaphore.acquire()" in src
    assert '"Retry-After"' in src
