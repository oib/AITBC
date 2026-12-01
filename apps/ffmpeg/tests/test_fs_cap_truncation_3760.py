"""Pins for AUDIT-FF-FS-CAP-TRUNCATES-SILENTLY-1 (#3760).

``-fs`` makes ffmpeg stop muxing at the output cap and still exit 0 —
``_validate_output`` accepted the shorter file and /process delivered and
billed it as completed. The service now probes the input duration and
fails the job when the validated output is meaningfully shorter.

The endpoint is invoked directly — no TestClient — with the subprocess
boundary (``_run_cmd``) and IPFS uploader mocked, per the no-real-ffmpeg
rule. The fake ffprobe distinguishes input from output by file content:
the spooled upload holds ``fakevideo`` bytes, the transcode output holds
``out``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_3760", Path(__file__).resolve().parents[1] / "main.py")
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


def _coro(**overrides):
    kwargs = {
        "request": _FakeRequest(),
        "file": _FakeUpload(),
        "output_format": "mp4",
        "codec": "h264",
        "resolution": "1080p",
        "bitrate": "5M",
        "job": None,
    }
    kwargs.update(overrides)
    return ffmpeg_main.process_video(**kwargs)


def _run_with_durations(input_secs: str | None, output_secs: str | None):
    """fake _run_cmd: ffprobe answers per file content, ffmpeg writes `out`."""

    async def fake_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            path = Path(cmd[-1])
            content = path.read_bytes() if path.exists() else b""
            if content == b"fakevideo":
                if input_secs is None:
                    return subprocess.CompletedProcess(cmd, 1, "", "unprobeable")
                return subprocess.CompletedProcess(cmd, 0, f"{input_secs}\n", "")
            if output_secs is None:
                return subprocess.CompletedProcess(cmd, 1, "", "unprobeable")
            return subprocess.CompletedProcess(cmd, 0, f"{output_secs}\n", "")
        if cmd[0] == "ffmpeg" and "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake_run


def _mock(monkeypatch, run) -> None:
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")


def test_truncated_output_fails_job(monkeypatch) -> None:
    """Input probes 2h, output probes 10min — the -fs cap cut the transcode;
    the job must fail instead of delivering and billing a fragment."""
    _mock(monkeypatch, _run_with_durations("7200", "600"))
    with pytest.raises(HTTPException) as ei:
        asyncio.run(_coro())
    assert ei.value.status_code == 500
    assert "truncated" in ei.value.detail


def test_full_length_output_passes(monkeypatch) -> None:
    """Guard: an honest transcode whose output duration matches the input
    still completes."""
    _mock(monkeypatch, _run_with_durations("100", "99"))
    resp = asyncio.run(_coro())
    assert resp.status_code == 200


def test_unprobeable_input_skips_truncation_check(monkeypatch) -> None:
    """ffprobe failing on the input must not fail jobs it cannot judge —
    the check is skipped, not guessed."""
    _mock(monkeypatch, _run_with_durations(None, "600"))
    resp = asyncio.run(_coro())
    assert resp.status_code == 200


def test_media_duration_returns_none_on_probe_failure(monkeypatch, tmp_path) -> None:
    async def failing(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", failing)
    f = tmp_path / "x.mp4"
    f.write_bytes(b"data")
    assert asyncio.run(ffmpeg_main._media_duration(str(f))) is None
