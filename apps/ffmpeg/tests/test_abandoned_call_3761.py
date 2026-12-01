"""Pins for AUDIT-FF-ABANDONED-CALL-STILL-RUNS-AND-BILLS-1 (#3761).

A /process call whose client has gone used to run to the end: the
transcode kept its slot, the output was uploaded, and a final billing
report settled the job for a response nobody receives. The service now
races the transcode against a disconnect watcher (killing the child via
_run_cmd's cancel path), skips the billing report for gone clients, and
both callers' HTTP timeouts outwait the service's ~4950s worst case.

The endpoint is invoked directly — no TestClient — with the subprocess
boundary (``_run_cmd``), IPFS uploader, and billing reporter mocked,
per the no-real-ffmpeg rule.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_3761", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)

REPO = Path(__file__).resolve().parents[3]


class _FakeUpload:
    filename = "clip.mp4"

    async def read(self, size: int = -1) -> bytes:
        if getattr(self, "_done", False):
            return b""
        self._done = True
        return b"fakevideo"


class _GoneRequest:
    """Request double whose is_disconnected() reports a departed client."""

    def __init__(self, gone: bool = True) -> None:
        self._gone = gone
        self.headers: dict = {}

    async def is_disconnected(self) -> bool:
        return self._gone


def _coro(request=None, **overrides):
    kwargs = {
        "request": request if request is not None else _GoneRequest(gone=False),
        "file": _FakeUpload(),
        "output_format": "mp4",
        "codec": "h264",
        "resolution": "1080p",
        "bitrate": "5M",
        "job": None,
    }
    kwargs.update(overrides)
    return ffmpeg_main.process_video(**kwargs)


def _fast_run(started: asyncio.Event | None = None):
    async def fake_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "100\n", "")
        if cmd[0] == "ffmpeg" and "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        if started is not None:
            started.set()
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake_run


def _mock(monkeypatch, run, billing: AsyncMock | None = None) -> AsyncMock:
    billing = billing or AsyncMock()
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", billing)
    monkeypatch.setattr(ffmpeg_main, "_DISCONNECT_POLL_SEC", 0.01, raising=False)
    return billing


def test_disconnect_during_transcode_kills_job_and_skips_billing(monkeypatch) -> None:
    """Client gone while ffmpeg runs: the task is cancelled, the job fails
    499, and neither IPFS upload nor the billing report happens."""
    started = asyncio.Event()

    async def hanging_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "100\n", "")
        if cmd[0] == "ffmpeg" and "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        started.set()
        await asyncio.sleep(3600)  # the 'long transcode'
        return subprocess.CompletedProcess(cmd, 0, "", "")

    billing = _mock(monkeypatch, hanging_run)
    ipfs_calls = []
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda p, n: ipfs_calls.append(n) or "cid")

    class _LateGoneRequest(_GoneRequest):
        """Client is present until the transcode actually starts, then gone."""

        async def is_disconnected(self) -> bool:
            return started.is_set()

    async def scenario():
        task = asyncio.ensure_future(_coro(request=_LateGoneRequest(gone=False)))
        await asyncio.wait_for(started.wait(), timeout=5)
        # Unfixed there is no disconnect race — the 'transcode' sleeps 3600s
        # and the wait_for below bounds the pin's death to ~10s.
        with pytest.raises(HTTPException) as ei:
            await asyncio.wait_for(task, timeout=10)
        assert ei.value.status_code == 499

    asyncio.run(scenario())
    billing.assert_not_awaited()
    assert not ipfs_calls


def test_disconnect_during_ipfs_skips_billing_report(monkeypatch) -> None:
    """Client leaves during the output upload: the transcode finished but
    the billing report must not fire for a response nobody receives."""
    gone = {"v": False}

    def slow_ipfs(path, name):
        gone["v"] = True  # client hangs up mid-upload
        time.sleep(0.2)  # give the watcher several poll cycles
        return "bafycid"

    billing = AsyncMock()
    _mock(monkeypatch, _fast_run(), billing)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", slow_ipfs)

    class _FlipRequest(_GoneRequest):
        async def is_disconnected(self) -> bool:
            return gone["v"]

    with pytest.raises(HTTPException) as ei:
        asyncio.run(_coro(request=_FlipRequest(gone=False)))
    assert ei.value.status_code == 499
    billing.assert_not_awaited()


def test_connected_client_completes_and_bills(monkeypatch) -> None:
    """Guard: a client that stays gets the normal completed+billed path."""
    billing = _mock(monkeypatch, _fast_run())
    resp = asyncio.run(_coro(request=_GoneRequest(gone=False)))
    assert resp.status_code == 200
    billing.assert_awaited_once()


def test_run_cmd_kills_child_on_cancellation() -> None:
    """Cancelling _run_cmd must kill the ffmpeg child — wait_for only
    cancels communicate(), which used to orphan the process."""

    async def scenario():
        task = asyncio.ensure_future(ffmpeg_main._run_cmd(["sleep", "47"], timeout=300))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The child must be dead by now — _run_cmd awaited proc.wait().
        check = subprocess.run(["pgrep", "-f", "sleep 47"], capture_output=True)
        assert check.returncode != 0, "orphaned 'sleep 47' survived task cancellation"

    asyncio.run(scenario())


def test_caller_timeouts_outwait_service_worst_case() -> None:
    """Miner (was 1800s) and CLI (was 3600s) used to abandon calls the
    service could still be billing — both must exceed ~4950s worst case."""
    miner_src = (REPO / "apps" / "miner" / "agent_task_services.py").read_text()
    cli_src = (REPO / "cli" / "aitbc_cli" / "commands" / "market" / "jobs.py").read_text()
    ffmpeg_block = miner_src.split("def _exec_ffmpeg", 1)[1].split("def ", 1)[0]
    assert "timeout=5400" in ffmpeg_block
    cli_block = cli_src.split('_read_response_json_capped(resp, "FFmpeg")', 1)[0]
    assert "timeout=5400" in cli_block
