"""Pins for AUDIT-FF-SAME-TOKEN-SECOND-CALL-SETTLES-FIRST-1 (#3759).

/process must admit at most one in-flight call per paid-job token: with no
per-job guard a buyer starts a long transcode, fires a tiny second call on
the same token, and whichever finishes first posts the billing report —
settling the escrow at that call's usage while the long output is still
delivered. The billing report must also never round a real transcode to a
literal 0 hours.

The endpoint is invoked directly — no TestClient — with the subprocess
boundary (``_run_cmd``), the IPFS uploader, and the billing reporter mocked,
per the no-real-ffmpeg rule.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_3759", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)


class _FakeUpload:
    filename = "clip.mp4"

    async def read(self, size: int = -1) -> bytes:
        if getattr(self, "_done", False):
            return b""
        self._done = True
        return b"fakevideo"


class _FakeRequest:
    def __init__(self, headers: dict | None = None) -> None:
        self.headers = headers or {}


def _coro(job=None, **overrides):
    kwargs = {
        "request": _FakeRequest(),
        "file": _FakeUpload(),
        "output_format": "mp4",
        "codec": "h264",
        "resolution": "1080p",
        "bitrate": "5M",
        "job": job,
    }
    kwargs.update(overrides)
    return ffmpeg_main.process_video(**kwargs)


def _blocking_run(started: asyncio.Event, release: asyncio.Event):
    async def fake_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        started.set()
        await release.wait()
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake_run


def _mock_common(monkeypatch, run) -> AsyncMock:
    billing = AsyncMock()
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", billing)
    return billing


def test_second_call_same_job_token_gets_429(monkeypatch) -> None:
    """Two overlapping /process calls on one job token: the second is refused
    while the first is in flight, and the slot frees when it completes."""
    started = asyncio.Event()
    release = asyncio.Event()
    _mock_common(monkeypatch, _blocking_run(started, release))

    async def scenario():
        first = asyncio.create_task(_coro(job={"job_id": "job-1", "provider_address": "0xabc"}))
        await asyncio.wait_for(started.wait(), timeout=5)

        # Unfixed, the second call is admitted and blocks inside ffmpeg like
        # the first — bound the wait so the pin fails fast instead of hanging.
        second = asyncio.create_task(_coro(job={"job_id": "job-1", "provider_address": "0xabc"}))
        done, _ = await asyncio.wait({second}, timeout=2)
        if not done:
            second.cancel()
            pytest.fail("second /process call on the same job token was admitted while the first was in flight")
        with pytest.raises(HTTPException) as ei:
            second.result()
        assert ei.value.status_code == 429

        # A different job token is unaffected.
        other = asyncio.create_task(_coro(job={"job_id": "job-2"}))
        await asyncio.sleep(0.05)
        assert not other.done() or other.exception() is None
        other.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await other

        release.set()
        resp = await first
        assert resp.status_code == 200

        # Guard released: the same job token may run again after completion.
        resp2 = await _coro(job={"job_id": "job-1"})
        assert resp2.status_code == 200

    asyncio.run(scenario())


def test_guard_released_on_ffmpeg_failure(monkeypatch) -> None:
    """A failed first call must not wedge the job token — the next call on the
    same job is admitted once the failure path releases the slot."""
    started = asyncio.Event()

    calls = {"n": 0}

    async def flaky_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        calls["n"] += 1
        started.set()
        if calls["n"] == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    _mock_common(monkeypatch, flaky_run)

    async def scenario():
        with pytest.raises(HTTPException) as ei:
            await _coro(job={"job_id": "job-3"})
        assert ei.value.status_code == 500
        await started.wait()
        resp = await _coro(job={"job_id": "job-3"})
        assert resp.status_code == 200

    asyncio.run(scenario())


def test_billing_report_never_rounds_real_work_to_zero(monkeypatch) -> None:
    """A sub-second-but-real transcode must report a nonzero
    processing_time_hours — settlement multiplies it by the hourly rate, so
    a literal 0 settles the escrow for free."""

    class _FakeTime:
        """main.py calls time.time() exactly twice on the success path
        (t_start, elapsed) — each call advances the clock by 0.1 s so the
        transcode 'ran' 100 ms without touching the real clock."""

        def __init__(self) -> None:
            self.t = 1000.0

        def time(self) -> float:
            v = self.t
            self.t += 0.1
            return v

    monkeypatch.setattr(ffmpeg_main, "time", _FakeTime())

    async def fake_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    billing = _mock_common(monkeypatch, fake_run)

    async def scenario():
        resp = await _coro(job={"job_id": "job-4"})
        assert resp.status_code == 200

    asyncio.run(scenario())
    billing.assert_awaited_once()
    metrics = billing.await_args.args[1]
    assert metrics["processing_time_hours"] > 0
