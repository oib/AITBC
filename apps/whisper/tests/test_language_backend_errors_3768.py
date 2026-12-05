"""Pins for AUDIT-WH-LANGUAGE-AND-BACKEND-ERRORS-AS-UNDECODABLE-1 (#3768).

Two defects shared one symptom — a 400 "Undecodable audio":

1. Language tags the regex admits but faster-whisper rejects ('en-US',
   'EN', 'zz') failed only after the whole clip was decoded and its
   features computed. The service now validates against the backend's own
   code list before spooling ('EN' normalizes to 'en').
2. Any ValueError/TypeError from the model backend got the same 400.
   The 400 mapping is now narrowed to the decode step via the
   ``_UndecodableMedia`` sentinel; model-backend errors stay 500s.
"""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_whisper_main_3768", Path(__file__).resolve().parents[1] / "main.py")
whisper = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(whisper)

_SRC = Path(__file__).resolve().parents[1] / "main.py"


class _FakeUpload:
    filename = "clip.wav"

    async def read(self, size: int = -1) -> bytes:
        if getattr(self, "_done", False):
            return b""
        self._done = True
        return b"RIFFfakeaudio"


def _call(monkeypatch, language):
    monkeypatch.setattr(whisper, "_model", object())
    req = SimpleNamespace(headers={}, state=SimpleNamespace(whisper_job=None))
    return asyncio.run(
        whisper.transcribe(
            request=req,
            file=_FakeUpload(),
            language=language,
            task="transcribe",
            beam_size=5,
        )
    )


def _spool_sentinel(monkeypatch):
    async def _boom(file, suffix):
        raise RuntimeError("spool reached")

    monkeypatch.setattr(whisper, "_ensure_temp_disk_space", lambda: None)
    monkeypatch.setattr(whisper, "_spool_upload", _boom)


def test_invalid_language_rejected_before_spool(monkeypatch):
    _spool_sentinel(monkeypatch)
    monkeypatch.setattr(whisper, "_language_codes", lambda: frozenset({"en", "de", "zh"}))
    for bad in ("en-US", "zz"):
        with pytest.raises(HTTPException) as ei:
            _call(monkeypatch, bad)
        assert ei.value.status_code == 400
        assert "unsupported language code" in ei.value.detail


def test_valid_language_passes_gate_and_normalizes(monkeypatch, tmp_path):
    """'EN' normalizes to 'en' and reaches the decode; an accepted code is not
    second-guessed."""
    seen = {}
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")

    async def _job(tmp_path_, language, task, beam_size, job=None):
        seen["language"] = language
        return {"full_text": [], "duration": 1.0, "language": "en", "language_probability": 1.0, "segment_list": []}

    async def _spool_ok(file, suffix):
        return str(audio)

    async def _no_billing(*a, **k):
        return True

    monkeypatch.setattr(whisper, "_ensure_temp_disk_space", lambda: None)
    monkeypatch.setattr(whisper, "_spool_upload", _spool_ok)
    monkeypatch.setattr(whisper, "_transcribe_job", _job)
    monkeypatch.setattr(whisper, "report_request_billing", _no_billing)
    monkeypatch.setattr(whisper, "_language_codes", lambda: frozenset({"en", "de"}))
    resp = asyncio.run(_call_coro(monkeypatch, "EN"))
    assert seen["language"] == "en"  # normalized before reaching the decode
    assert resp.status_code == 200


async def _call_coro(monkeypatch, language):
    monkeypatch.setattr(whisper, "_model", object())
    req = SimpleNamespace(headers={}, state=SimpleNamespace(whisper_job=None))
    return await whisper.transcribe(
        request=req,
        file=_FakeUpload(),
        language=language,
        task="transcribe",
        beam_size=5,
    )


def test_decode_error_maps_to_400_but_backend_error_stays_500():
    src = _SRC.read_text()
    # Decode failures are wrapped in the sentinel inside _transcribe_sync...
    assert "raise _UndecodableMedia" in src
    # ...and only the sentinel maps to 400 in _transcribe_job.
    job_src = src[src.index("async def _transcribe_job") : src.index("def _consume_task_exception")]
    assert "except _UndecodableMedia" in job_src
    assert "except _decode_errors" not in job_src


def test_language_codes_lazy_import():
    # empty when faster-whisper absent (test venv)
    codes = whisper._language_codes()  # noqa: SLF001
    assert isinstance(codes, frozenset)
