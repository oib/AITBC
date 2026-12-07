"""Paid upload admission happens before multipart parsing (#3762)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import starlette.requests
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_admission", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)

_AUTH_HEADERS = {"X-Access-Key": "a" * 32, "X-Access-Secret": "secret", "X-Job-Id": "job"}


def _post_upload(client: TestClient, *, authorized: bool = True):
    headers = _AUTH_HEADERS if authorized else {}
    return client.post(
        "/process",
        files={"file": ("clip.mp4", b"fakevideo", "video/mp4")},
        data={"output_format": "mp4", "codec": "h264", "resolution": "1080p", "bitrate": "5M"},
        headers=headers,
    )


def _patch_valid_job(monkeypatch) -> list[tuple[str, str]]:
    verify_calls: list[tuple[str, str]] = []

    async def fake_verify(access_key, access_secret):
        verify_calls.append((access_key, access_secret))
        return {"job_id": "job", "service_type": "ffmpeg", "provider_address": "wallet"}

    monkeypatch.setattr(shop_gate, "_verify", fake_verify)
    # #4384 service/provider binding — this fixture's job must pass it.
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ffmpeg"}))
    monkeypatch.setattr(shop_gate, "_provider_signing_key", lambda _addr: "0xkey")
    monkeypatch.setattr(ffmpeg_main, "_inflight", 0)
    return verify_calls


def _patch_endpoint_probe_unavailable(monkeypatch) -> None:
    async def unavailable():
        raise ffmpeg_main.HTTPException(status_code=503, detail="startup accelerator unavailable")

    monkeypatch.setattr(ffmpeg_main, "_require_hwaccel", unavailable)


@pytest.mark.parametrize(
    ("authorized", "full", "startup_error", "expected_status"),
    [
        (False, False, None, 401),
        (True, True, None, 503),
        (True, False, "startup accelerator unavailable", 503),
    ],
)
def test_rejected_paid_upload_never_reads_multipart_form(
    monkeypatch, authorized, full, startup_error, expected_status
) -> None:
    _patch_valid_job(monkeypatch)
    _patch_endpoint_probe_unavailable(monkeypatch)
    monkeypatch.setattr(ffmpeg_main.app.state, "accelerator_error", startup_error, raising=False)
    if full:
        monkeypatch.setattr(ffmpeg_main, "_inflight", ffmpeg_main._MAX_CONCURRENT)

    form_calls = []
    original_form = starlette.requests.Request.form

    def recording_form(self):
        form_calls.append(self)
        return original_form(self)

    monkeypatch.setattr(starlette.requests.Request, "form", recording_form)

    resp = _post_upload(TestClient(ffmpeg_main.app), authorized=authorized)

    assert resp.status_code == expected_status
    assert form_calls == []


def _fake_ffmpeg_run(monkeypatch) -> list[list[str]]:
    commands: list[list[str]] = []

    async def fake_run(cmd, timeout):
        commands.append(list(cmd))
        if cmd == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" in cmd:
            Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")
    return commands


def test_lifespan_probe_once_and_slot_released_for_invalid_and_valid_uploads(monkeypatch) -> None:
    verify_calls = _patch_valid_job(monkeypatch)
    commands = _fake_ffmpeg_run(monkeypatch)
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", report)

    with TestClient(ffmpeg_main.app) as client:
        invalid = client.post(
            "/process",
            files={"unexpected": ("clip.mp4", b"fakevideo", "video/mp4")},
            headers=_AUTH_HEADERS,
        )
        assert invalid.status_code == 422
        assert ffmpeg_main._inflight == 0

        valid = _post_upload(client)
        assert valid.status_code == 200, valid.text
        assert ffmpeg_main._inflight == 0

    assert sum(cmd == ["ffmpeg", "-hwaccels"] for cmd in commands) == 1
    assert verify_calls == [("a" * 32, "secret"), ("a" * 32, "secret")]
    report.assert_awaited_once()
    assert report.await_args.kwargs["provider_address"] == "wallet"
