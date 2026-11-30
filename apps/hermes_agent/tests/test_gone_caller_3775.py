"""Pins for AUDIT-HE-GONE-CALLER-STILL-RUNS-AND-BILLS-1 (#3775).

A caller that disconnects mid-run was still served to completion and the
final duration_minutes billing report still posted — every caller gives
up long before the service's own limit. Worse, the code comment claimed a
disconnect cancels the task; Starlette leaves it running.

Desired behaviour: a watcher polls request.is_disconnected() during the
run, kills the process group on disconnect, answers 499, and skips the
billing report.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3775", _MAIN_PATH)
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3775"] = hermes
_spec.loader.exec_module(hermes)


def _configure(monkeypatch, fake_hermes: Path) -> None:
    monkeypatch.setattr(hermes, "_HERMES_PATH", str(fake_hermes))
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", str(fake_hermes))
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "test-model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "test-provider")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "web")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])


def _sleeping_hermes(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-hermes"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    return fake


def _quick_hermes(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-hermes"
    fake.write_text('#!/bin/sh\necho "done"\n')
    fake.chmod(0o755)
    return fake


class _DisconnectAfter:
    """is_disconnected() stub: False until `after` polls, then True."""

    def __init__(self, after: int):
        self.calls = 0
        self.after = after
        self.headers = {"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-1"}

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self.calls > self.after


@pytest.mark.asyncio
async def test_disconnect_kills_run_skips_billing(tmp_path, monkeypatch):
    _configure(monkeypatch, _sleeping_hermes(tmp_path))
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(hermes, "report_request_billing", report)

    req = hermes.HermesRunRequest(prompt="x", max_time=60)
    raw = _DisconnectAfter(after=1)
    out = await asyncio.wait_for(hermes._run_hermes_inner(req, raw, provider_address="0xprovider"), timeout=30)
    assert out.status_code == 499
    report.assert_not_called()


@pytest.mark.asyncio
async def test_connected_run_still_completes_and_bills(tmp_path, monkeypatch):
    """Regression: a live caller is unaffected — run completes, billing posts."""
    _configure(monkeypatch, _quick_hermes(tmp_path))
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(hermes, "report_request_billing", report)

    req = hermes.HermesRunRequest(prompt="x", max_time=30)
    raw = SimpleNamespace(
        headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-1"},
        is_disconnected=AsyncMock(return_value=False),
    )
    out = await hermes._run_hermes_inner(req, raw, provider_address="0xprovider")
    assert out.status_code == 200
    assert b'"completed"' in out.body
    report.assert_awaited_once()


def test_source_pins_watcher_and_499():
    src = _MAIN_PATH.read_text()
    assert "is_disconnected" in src
    assert "status_code=499" in src
    # The stale claim that a disconnect cancels the task must stay corrected.
    assert "NOT a client disconnect" in src
