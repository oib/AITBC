"""#3684 pins: paid inference jobs must honor a bounded num_predict/max_tokens
and cap prompt length — they previously hardcoded num_predict=24 and
forwarded any-size prompts."""

from __future__ import annotations

from typing import Any

import pytest

import miner_job_execution as mje


class _StubOllama:
    """Stands in for AITBCHTTPClient; captures the /api/generate payload."""

    last_json: dict[str, Any] = {}

    def __init__(self, *a, **kw):
        pass

    def post(self, path, json=None, **kw):
        type(self).last_json = json or {}
        return {"response": "ok", "eval_count": 5}


def _patch_ollama(monkeypatch):
    _StubOllama.last_json = {}
    monkeypatch.setattr(mje, "AITBCHTTPClient", _StubOllama)
    submitted: dict[str, Any] = {}
    monkeypatch.setattr(mje, "_submit_success", lambda *a, **kw: submitted.update({"args": a, "kw": kw}) or True)
    failures: list[str] = []
    monkeypatch.setattr(mje, "_submit_failure", lambda *a, **kw: failures.append(str(a)) or False)
    return submitted, failures


def _job(payload: dict[str, Any]) -> dict[str, Any]:
    return {"job_id": "j1", "payload": payload}


_MODELS = ["llama3.2:latest"]


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"prompt": "hi", "num_predict": 128}, 128),
        ({"prompt": "hi", "max_tokens": 64}, 64),
        ({"prompt": "hi", "num_predict": 99999}, 512),
        ({"prompt": "hi"}, 512),
        ({"prompt": "hi", "num_predict": "abc"}, 512),
        ({"prompt": "hi", "num_predict": -5}, 1),
    ],
)
def test_num_predict_bounded_from_payload(monkeypatch, payload, expected):
    _patch_ollama(monkeypatch)
    assert mje._execute_inference(_job(payload), _MODELS) is True
    assert _StubOllama.last_json["options"]["num_predict"] == expected


def test_prompt_over_cap_fails_job(monkeypatch):
    _patch_ollama(monkeypatch)
    with pytest.raises(RuntimeError, match="cap"):
        mje._execute_inference(_job({"prompt": "x" * 32001}), _MODELS)


def test_prompt_at_cap_runs(monkeypatch):
    submitted, _ = _patch_ollama(monkeypatch)
    assert mje._execute_inference(_job({"prompt": "x" * 32000, "num_predict": 8}), _MODELS) is True
    assert _StubOllama.last_json["options"]["num_predict"] == 8
