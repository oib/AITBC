"""Pins for AUDIT-WH-UPLOAD-SPOOLED-BEFORE-AUTH-BUSY-DISK-1 (#3770).

FastAPI resolves ``UploadFile``/``Form`` params via ``request.form()``,
which spools the whole multipart body to tmpfs *during* dependency
solving — so auth, the busy-slot check and the disk floor only ran after
the bytes were already on disk, and an unauthenticated caller could fill
tmpfs. The fix adds ``_gate_transcribe_pre_body`` middleware that runs
those checks before the body is read and hands the verified job to the
endpoint through ``request.state``; the endpoint no longer Depends on
``require_job_access`` (which would verify the token a second time).
"""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_whisper_main_3770", Path(__file__).resolve().parents[1] / "main.py")
whisper = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(whisper)

_SRC = Path(__file__).resolve().parents[1] / "main.py"


class _Req:
    def __init__(self, method="POST", path="/transcribe", headers=None):
        self.method = method
        self.url = SimpleNamespace(path=path)
        self.headers = headers or {}
        self.state = SimpleNamespace()


async def _call_next(request):
    return "passed"


def _run(req):
    return asyncio.run(whisper._gate_transcribe_pre_body(req, _call_next))  # noqa: SLF001


@pytest.fixture(autouse=True)
def _clean_slot():
    saved = whisper._inflight  # noqa: SLF001
    whisper._inflight = 0  # noqa: SLF001
    yield
    whisper._inflight = saved  # noqa: SLF001


def test_unauthenticated_transcribe_refused_before_body(monkeypatch):
    monkeypatch.setattr(
        whisper,
        "require_job_access",
        AsyncMock(side_effect=HTTPException(status_code=401, detail="access token required")),
    )
    resp = _run(_Req())
    assert resp.status_code == 401
    assert resp.body and b"access token required" in resp.body


def test_busy_slot_refused_before_body(monkeypatch):
    monkeypatch.setattr(whisper, "require_job_access", AsyncMock(return_value={"job_id": "j"}))
    whisper._inflight = whisper._MAX_CONCURRENT  # noqa: SLF001
    resp = _run(_Req())
    assert resp.status_code == 503
    assert b"busy" in resp.body


def test_disk_floor_refused_before_body(monkeypatch):
    monkeypatch.setattr(whisper, "require_job_access", AsyncMock(return_value={"job_id": "j"}))

    def _no_disk():
        raise HTTPException(status_code=503, detail="Insufficient disk space for transcription")

    monkeypatch.setattr(whisper, "_ensure_temp_disk_space", _no_disk)  # noqa: SLF001
    resp = _run(_Req())
    assert resp.status_code == 503
    assert b"disk space" in resp.body


def test_authenticated_free_slot_passes_and_hands_off_job(monkeypatch):
    job = {"job_id": "j", "provider_address": "0xabc"}
    verify = AsyncMock(return_value=job)
    monkeypatch.setattr(whisper, "require_job_access", verify)
    req = _Req()
    resp = _run(req)
    assert resp == "passed"
    verify.assert_awaited_once_with(req)
    assert req.state.whisper_job == job


def test_non_transcribe_paths_pass_through_without_auth(monkeypatch):
    verify = AsyncMock(side_effect=AssertionError("auth must not run"))
    monkeypatch.setattr(whisper, "require_job_access", verify)
    assert _run(_Req(path="/health")) == "passed"
    assert _run(_Req(method="GET")) == "passed"


def test_endpoint_reads_job_from_request_state_not_depends():
    src = _SRC.read_text()
    assert "Depends(require_job_access)" not in src
    assert 'getattr(getattr(request, "state", None), "whisper_job", None)' in src


def test_gate_is_outermost_middleware():
    """Starlette wraps last-registered first: the gate must be defined after
    ``_reject_oversized_body`` so unauthenticated callers get 401 before any
    size handling."""
    src = _SRC.read_text()
    assert src.index("async def _reject_oversized_body") < src.index("async def _gate_transcribe_pre_body")


def test_nginx_whisper_location_capped_at_app_limit():
    conf = (Path(__file__).resolve().parents[3] / "examples/nginx/nginx-aitbc.conf.example").read_text()
    start = conf.index("location /whisper/")
    block = conf[start : conf.index("\n    }", start)]
    # _MAX_BODY_BYTES = 100MiB upload + 1MiB slack = 101MiB.
    assert "client_max_body_size 101m" in block
