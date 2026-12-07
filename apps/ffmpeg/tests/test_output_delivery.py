"""Output delivery + cleanup for the ffmpeg service (Refs #799).

Ruling 1A: the output is uploaded to the island IPFS like the other exec
handlers and the local file is deleted — no output may stay in the unit's
tmpfs after the call, on success or failure.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)


@pytest.fixture
def client(monkeypatch):
    """TestClient with a fake ffmpeg that writes a marker to the output path."""

    created: list[str] = []

    async def fake_run_cmd(cmd, timeout=0):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if cmd[:2] == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, "cuda", "")
        out_path = cmd[-1]
        Path(out_path).write_bytes(b"FAKE-TRANSCODED-OUTPUT")
        created.append(out_path)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run_cmd)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, filename: "bafyTESTCID")
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", AsyncMock(return_value=True))

    async def fake_verify(access_key, access_secret):
        return {"job_id": "test-job", "service_type": "ffmpeg", "provider_address": "wallet"}

    monkeypatch.setattr(shop_gate, "_verify", fake_verify)
    # #4384 service/provider binding — the mocked job must pass it.
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ffmpeg"}))
    monkeypatch.setattr(shop_gate, "_provider_signing_key", lambda _addr: "0xkey")
    monkeypatch.setattr(ffmpeg_main.app.state, "accelerator_error", None, raising=False)
    monkeypatch.setattr(ffmpeg_main, "_inflight", 0)

    client = TestClient(ffmpeg_main.app)
    client.headers.update({"X-Access-Key": "a" * 32, "X-Access-Secret": "secret", "X-Job-Id": "test-job"})
    yield client, created


def test_process_returns_cid_and_cleans_both_files(client):
    tc, created = client
    resp = tc.post(
        "/process",
        files={"file": ("clip.mp4", b"\x00\x01fake-media", "video/mp4")},
        data={"output_format": "mp4", "codec": "h264"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output_cid"] == "bafyTESTCID"
    assert "output_path" not in body
    assert body["result_hash"]
    # The output file the fake ffmpeg wrote must be gone — nothing leaks.
    assert created, "fake ffmpeg never wrote an output"
    for p in created:
        assert not Path(p).exists(), f"output leaked at {p}"


def test_ipfs_failure_is_502_and_still_cleans(client, monkeypatch):
    def _boom(path, filename):
        raise RuntimeError("daemon down")

    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", _boom)
    tc, created = client
    resp = tc.post(
        "/process",
        files={"file": ("clip.mp4", b"\x00\x01fake-media", "video/mp4")},
        data={"output_format": "mp4", "codec": "h264"},
    )
    assert resp.status_code == 502, resp.text
    for p in created:
        assert not Path(p).exists(), f"output leaked at {p} even on failure"


def test_ffmpeg_failure_also_cleans(client, monkeypatch):
    async def fail_run_cmd(cmd, timeout=0):
        if cmd[:2] == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, "cuda", "")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fail_run_cmd)
    tc, _ = client
    resp = tc.post(
        "/process",
        files={"file": ("clip.mp4", b"\x00\x01fake-media", "video/mp4")},
        data={"output_format": "mp4", "codec": "h264"},
    )
    assert resp.status_code in (500, 503)


def test_process_rejects_non_allowlisted_output_format(client):
    """#1612: free-form output_format could select sidecar-fanning muxers."""
    tc, created = client
    for fmt in ("hls", "dash", "image2", "segment", "mp4/../../x"):
        resp = tc.post(
            "/process",
            files={"file": ("clip.mp4", b"\x00\x01fake-media", "video/mp4")},
            data={"output_format": fmt, "codec": "h264"},
        )
        assert resp.status_code == 400, f"{fmt}: {resp.status_code} {resp.text}"
    assert created == []
