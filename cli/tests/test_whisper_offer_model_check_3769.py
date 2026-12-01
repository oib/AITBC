"""Pins for AUDIT-WH-PAID-MODEL-AND-DECODE-OPTIONS-IGNORED-1 (#3769), CLI half.

``_verify_whisper`` probed /health for readiness but never compared the
offer's ``model_or_variant`` with the model the service actually loaded —
an offer for ``large-v3`` against a ``base`` instance published cleanly
and every paid job then 403'd. The check now aborts on mismatch, the
same binding ``_verify_ollama`` applies.
"""

from __future__ import annotations

import pytest
from click import Abort

import aitbc_cli.commands.market.offers as offers_mod


class _Client:
    def __init__(self, payload):
        self._payload = payload

    def get(self, path, **kwargs):
        return self._payload


def _patch_health(monkeypatch, payload):
    monkeypatch.setattr(offers_mod, "AITBCHTTPClient", lambda *a, **kw: _Client(payload))


def test_verify_whisper_aborts_on_model_mismatch(monkeypatch):
    _patch_health(monkeypatch, {"ready": True, "model": "base", "device": "cuda"})
    with pytest.raises(Abort):
        offers_mod._verify_whisper("large-v3")


def test_verify_whisper_passes_on_match(monkeypatch):
    _patch_health(monkeypatch, {"ready": True, "model": "base", "device": "cuda"})
    offers_mod._verify_whisper("base")  # no Abort


def test_verify_whisper_still_aborts_when_not_ready(monkeypatch):
    _patch_health(monkeypatch, {"ready": False, "model": "base"})
    with pytest.raises(Abort):
        offers_mod._verify_whisper("base")
