"""Pins for AUDIT-WH-PAID-MODEL-AND-DECODE-OPTIONS-IGNORED-1 (#3769).

``/transcribe`` accepted ``model``/``deterministic``/``seed`` form fields
from the miner and silently dropped all of them: a job bought as
``large-v3`` was served by the loaded ``base`` model, and the miner's
success record still named the requested model. The fix binds the
verified job's ``model`` (and any caller-supplied ``model``) to the
loaded model — the ollama_gate pattern — and refuses ``deterministic``/
``seed`` loudly since faster-whisper has no equivalent. The CLI offer
check aborts when the offer's model differs from the loaded one.
"""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

_spec = importlib.util.spec_from_file_location("aitbc_whisper_main_3769", Path(__file__).resolve().parents[1] / "main.py")
whisper = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(whisper)

_SRC = Path(__file__).resolve().parents[1] / "main.py"


def test_binding_helper_matrix(monkeypatch):
    monkeypatch.setattr(whisper, "_model_name", "base")
    # paid model == loaded model, no form model -> ok
    assert whisper._model_binding_error({"model": "base"}, None) is None  # noqa: SLF001
    # form model agrees with paid model -> ok
    assert whisper._model_binding_error({"model": "base"}, "base") is None  # noqa: SLF001
    # paid job for a model this instance does not serve -> refused
    err = whisper._model_binding_error({"model": "large-v3"}, None)  # noqa: SLF001
    assert err and "large-v3" in err and "base" in err
    # form model contradicts the paid job -> refused
    err = whisper._model_binding_error({"model": "base"}, "large-v3")  # noqa: SLF001
    assert err == "model does not match the paid job"
    # #4385: a verified job that names no model fails closed — the same rule
    # ollama_gate adopted in #4042; previously the form model decided alone.
    for job in ({}, {"model": None}, {"model": ""}, {"model": 7}):
        err = whisper._model_binding_error(job, "base")  # noqa: SLF001
        assert err == "paid job does not name a model"
        err = whisper._model_binding_error(job, None)  # noqa: SLF001
        assert err == "paid job does not name a model"
    # nothing requested at all (no verified job — direct/test path) -> serve
    # the loaded model
    assert whisper._model_binding_error(None, None) is None  # noqa: SLF001


class _FakeUpload:
    filename = "clip.wav"

    async def read(self, size: int = -1) -> bytes:
        if getattr(self, "_done", False):
            return b""
        self._done = True
        return b"RIFFfakeaudio"


def _request(job=None):
    req = SimpleNamespace(
        headers={},
        state=SimpleNamespace(whisper_job=job),
    )
    return req


def _call(monkeypatch, job=None, **form):
    monkeypatch.setattr(whisper, "_model", object())
    kwargs = {
        "request": _request(job),
        "file": _FakeUpload(),
        "language": None,
        "task": "transcribe",
        "beam_size": 5,
        "model": None,
        "deterministic": False,
        "seed": None,
    }
    kwargs.update(form)
    return asyncio.run(whisper.transcribe(**kwargs))


def test_paid_model_mismatch_refused_before_spool(monkeypatch):
    with pytest.raises(HTTPException) as ei:
        _call(monkeypatch, job={"model": "large-v3"})
    assert ei.value.status_code == 403


def test_model_less_paid_job_refused_before_spool(monkeypatch):
    """#4385: a verified job carrying no model is refused — the offer could
    not be resolved, so there is nothing honest to bind against."""
    with pytest.raises(HTTPException) as ei:
        _call(monkeypatch, job={"provider_address": "0xP"})
    assert ei.value.status_code == 403
    assert "does not name a model" in ei.value.detail


def test_deterministic_and_seed_refused_loudly(monkeypatch):
    for form in ({"deterministic": True}, {"seed": 7}):
        with pytest.raises(HTTPException) as ei:
            _call(monkeypatch, job={"model": "base"}, **form)
        assert ei.value.status_code == 400
        assert "not supported" in ei.value.detail


def test_matching_paid_model_passes_binding(monkeypatch):
    """A paid job for the loaded model reaches the spool stage — proven by a
    sentinel raised from _spool_upload, past every validation gate."""

    async def _spool_reached(file, suffix):
        raise RuntimeError("spool reached")

    monkeypatch.setattr(whisper, "_model", object())
    monkeypatch.setattr(whisper, "_ensure_temp_disk_space", lambda: None)
    monkeypatch.setattr(whisper, "_spool_upload", _spool_reached)
    with pytest.raises(RuntimeError, match="spool reached"):
        _call(monkeypatch, job={"model": "base"}, model="base")


def test_source_declares_the_form_fields():
    src = _SRC.read_text()
    for field in ("model: str | None = Form", "deterministic: bool = Form", "seed: int | None = Form"):
        assert field in src
