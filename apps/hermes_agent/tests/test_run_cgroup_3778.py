"""Pins for AUDIT-HE-SETSID-ESCAPEE-RESIDUAL-UNREGISTERED-1 (#3778).

A descendant that calls setsid escapes the per-run killpg sweep — it leaves
the process group but stays in the same cgroup. Each run is now contained
in a per-run cgroup under the unit's delegated subtree: the child self-moves
before exec, and ``cgroup.kill`` SIGKILLs every member when the run ends.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import signal
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

# Same unique-module-name convention as the sibling suites.
_APP_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3778", _APP_DIR / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3778"] = hermes
_spec.loader.exec_module(hermes)

HermesRunRequest = hermes.HermesRunRequest


def _patch_run_env(monkeypatch: pytest.MonkeyPatch, fake: Path) -> None:
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake))
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "core")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])


def test_create_run_cgroup_under_delegated_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hermes, "_service_cgroup_dir", lambda: str(tmp_path))
    d1 = hermes._create_run_cgroup()
    d2 = hermes._create_run_cgroup()
    assert d1 and d2 and d1 != d2
    assert Path(d1).parent == tmp_path
    assert Path(d1).name.startswith("run-")
    assert Path(d1).is_dir()


def test_create_run_cgroup_none_without_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    """No delegated cgroup (dev run, cgroup v1, Delegate= missing) -> None,
    and the run keeps the legacy killpg-only path rather than failing."""
    monkeypatch.setattr(hermes, "_service_cgroup_dir", lambda: None)
    assert hermes._create_run_cgroup() is None


def test_wrap_in_cgroup_self_moves_before_exec() -> None:
    """sh writes its own pid to cgroup.procs then execs — the process is
    inside the cgroup before the payload exists, so no fork races the move."""
    wrapped = hermes._wrap_in_cgroup(["/opt/hermes", "-z", "prompt"], "/sys/fs/cgroup/x/cgroup.procs")
    assert wrapped[:3] == ["/bin/sh", "-c", 'echo $$ > "$1" && shift && exec "$@"']
    assert wrapped[3] == "aitbc-hermes-run"
    assert wrapped[4] == "/sys/fs/cgroup/x/cgroup.procs"
    assert wrapped[5:] == ["/opt/hermes", "-z", "prompt"]


def test_kill_run_cgroup_prefers_cgroup_kill(tmp_path: Path) -> None:
    """cgroup.kill (kernel >= 5.14) is the atomic escapee-reaching kill."""
    kill_file = tmp_path / "cgroup.kill"
    kill_file.write_text("")
    hermes._kill_run_cgroup(str(tmp_path))
    assert kill_file.read_text() == "1"


def test_kill_run_cgroup_falls_back_to_procs_sweep(tmp_path: Path) -> None:
    """Pre-5.14 kernels lack cgroup.kill: SIGKILL each cgroup.procs member."""
    proc = __import__("subprocess").Popen(["sleep", "300"], start_new_session=True)
    try:
        (tmp_path / "cgroup.procs").write_text(f"{proc.pid}\n")
        hermes._kill_run_cgroup(str(tmp_path))
        proc.wait(timeout=10)
        assert proc.returncode == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_kill_run_cgroup_none_is_noop() -> None:
    hermes._kill_run_cgroup(None)  # must not raise


def test_sweep_removes_only_empty_run_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "run-1-1"
    empty.mkdir()
    live = tmp_path / "run-2-2"
    live.mkdir()
    (live / "cgroup.procs").write_text("123\n")
    other = tmp_path / "other-dir"
    other.mkdir()
    monkeypatch.setattr(hermes, "_service_cgroup_dir", lambda: str(tmp_path))
    hermes._sweep_stale_run_cgroups()
    assert not empty.exists()
    assert live.exists() and other.exists()


@pytest.mark.asyncio
async def test_run_uses_cgroup_wrapper_and_kills_on_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: with a delegated cgroup the spawned argv is the sh
    self-move wrapper, and cgroup.kill fires when the run completes."""
    base = tmp_path / "cg"
    base.mkdir()
    prepared = tmp_path / "prepared-run"
    prepared.mkdir()
    (prepared / "cgroup.kill").write_text("")

    monkeypatch.setattr(hermes, "_service_cgroup_dir", lambda: str(base))
    # Deterministic run dir so we can watch its cgroup.kill file.
    monkeypatch.setattr(hermes, "_create_run_cgroup", lambda: str(prepared))

    fake = tmp_path / "fake-hermes"
    fake.write_text('#!/bin/sh\necho "done"\n')
    fake.chmod(0o755)
    _patch_run_env(monkeypatch, fake)

    resp = await hermes._run_hermes_inner(HermesRunRequest(prompt="x", max_time=30))
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["text"] == "done"
    assert (prepared / "cgroup.kill").read_text() == "1"


@pytest.mark.asyncio
async def test_run_without_cgroup_keeps_legacy_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No delegated cgroup -> no sh wrapper: the payload argv reaches exec
    exactly as before (dev runs, cgroup v1, Delegate= missing)."""
    captured: dict[str, object] = {}

    class _FakeProc:
        returncode = 0
        pid = 999999

        async def wait(self):
            return 0

        def kill(self):
            pass

    class _Stream:
        async def read(self, n):
            return b""

    _FakeProc.stdout = _Stream()
    _FakeProc.stderr = _Stream()

    async def fake_exec(*args, **kwargs):
        captured["argv"] = list(args)
        return _FakeProc()

    monkeypatch.setattr(hermes, "_service_cgroup_dir", lambda: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    fake = tmp_path / "fake-hermes"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    _patch_run_env(monkeypatch, fake)

    await hermes._run_hermes_inner(HermesRunRequest(prompt="x", max_time=30))
    argv = captured["argv"]
    assert argv[0] == str(fake), f"expected direct exec, got wrapper: {argv}"


@pytest.mark.asyncio
async def test_cgroup_kill_fires_on_timeout_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The escapee kill must not depend on the run succeeding — a timed-out
    paid run still gets cgroup.kill before the 504."""
    prepared = tmp_path / "prepared-run"
    prepared.mkdir()
    (prepared / "cgroup.kill").write_text("")
    monkeypatch.setattr(hermes, "_create_run_cgroup", lambda: str(prepared))

    fake = tmp_path / "fake-hermes"
    fake.write_text("#!/bin/sh\nsleep 300\n")
    fake.chmod(0o755)
    _patch_run_env(monkeypatch, fake)
    monkeypatch.setattr(hermes, "_POST_KILL_DRAIN_SECONDS", 1.0)

    with pytest.raises(HTTPException) as exc:
        await hermes._run_hermes_inner(HermesRunRequest(prompt="x", max_time=1))
    assert exc.value.status_code == 504
    assert (prepared / "cgroup.kill").read_text() == "1"


def test_unit_file_has_delegate() -> None:
    """Without Delegate=yes the service user cannot create run-* cgroups —
    the whole mechanism silently degrades to killpg-only."""
    unit = (_APP_DIR / "aitbc-hermes-agent.service").read_text()
    assert "Delegate=yes" in unit
