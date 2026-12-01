"""Regression test for HERMES-PROC-1 (#1473).

On max_time timeout the run must kill the whole process group: the agent
runs with start_new_session=True, so grandchildren (tool subprocesses)
share its process group. Killing only the direct child leaves grandchildren
holding the stdout/stderr pipes and communicate() blocks until they exit —
the enforced time bound is then a lie.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

# Load under a unique module name — sibling root-layout apps ship their own
# main.py and a bare ``import main`` collides in sys.modules across suites
# (whoever imports first wins; the loser's tests get the wrong FastAPI app).
# Same convention as test_smoke.py in this directory. Registered in
# sys.modules so importlib.reload() in sibling tests keeps working.
_spec = importlib.util.spec_from_file_location("aitbc_hermes_main", Path(__file__).resolve().parents[1] / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main"] = hermes
_spec.loader.exec_module(hermes)

HermesRunRequest = hermes.HermesRunRequest


@pytest.mark.asyncio
async def test_timeout_kills_process_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A timed-out run returns 504 promptly even when a grandchild holds the pipes."""
    fake = tmp_path / "fake-hermes"
    # Spawns a background child that inherits stdout/stderr, then sleeps
    # itself — exactly the shape that used to hang communicate() for the
    # grandchild's full lifetime after proc.kill().
    fake.write_text("#!/bin/sh\nsleep 300 &\nexec sleep 300\n")
    fake.chmod(0o755)

    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    # Non-empty shop defaults so _validated_allowlists() (#1804) resolves a
    # non-empty allow set — an empty default + empty allowlist is a 503 by
    # design, and these tests exercise the post-spawn timeout paths.
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])

    request = HermesRunRequest(prompt="x", max_time=1)
    start = time.monotonic()
    with pytest.raises(HTTPException) as exc_info:
        await hermes._run_hermes_inner(request)
    elapsed = time.monotonic() - start

    assert exc_info.value.status_code == 504
    # communicate() must not wait out the grandchildren's 300s sleeps.
    assert elapsed < 60


@pytest.mark.asyncio
async def test_timeout_bounds_drain_past_group_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A grandchild that escaped the process group cannot stretch the bound.

    ``setsid`` puts the sleeper in a new session AND a new process group, so
    os.killpg(proc.pid) cannot reach it; it keeps the inherited pipes open
    forever. The post-kill drain is capped by _POST_KILL_DRAIN_SECONDS, so
    the 504 still returns promptly (#1473 residual).
    """
    fake = tmp_path / "fake-hermes"
    fake.write_text("#!/bin/sh\nsetsid sleep 300 &\nexec sleep 300\n")
    fake.chmod(0o755)

    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    # Non-empty shop defaults so _validated_allowlists() (#1804) resolves a
    # non-empty allow set — an empty default + empty allowlist is a 503 by
    # design, and these tests exercise the post-spawn timeout paths.
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "_POST_KILL_DRAIN_SECONDS", 1.0)

    request = HermesRunRequest(prompt="x", max_time=1)
    start = time.monotonic()
    with pytest.raises(HTTPException) as exc_info:
        await hermes._run_hermes_inner(request)
    elapsed = time.monotonic() - start

    assert exc_info.value.status_code == 504
    # 1s max_time + ~1s drain bound — nowhere near the escapee's 300s sleep.
    assert elapsed < 30
