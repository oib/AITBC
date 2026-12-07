"""Pins for AUDIT-LAND-HERMES-NO-PROVIDER-WALLET-ACCESS-1 (#4416).

aitbc-hermes cannot read the provider wallet dir, so it can neither sign
billing reports (#2365) nor pass the #4384 provider binding — and nothing
reported the gap. /ready and /health now name ``billing_signing`` via the
same coarse ``billing_signing_ready()`` check ollama-gate's /health uses.
The custody fix itself (group membership vs run-as-aitbc) is an operator
decision; this makes the gap visible either way.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_4416", Path(__file__).resolve().parents[1] / "main.py")
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_4416"] = hermes
_spec.loader.exec_module(hermes)

import aitbc.shop_gate as shop_gate


def _configure(monkeypatch):
    """Fully-working paid-run config except the signing check under test."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", "/bin/hermes")
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", "/bin/hermes-python")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "shop/model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "shopprov")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "web,memory")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "_HERMES_RUN_API_KEY", "")
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"hermes"}))


def test_ready_503_names_missing_billing_signing(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(hermes, "billing_signing_ready", lambda: False)
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert "billing_signing" in json.loads(resp.body)["failed_checks"]
    assert asyncio.run(hermes.health())["ready"] is False


def test_ready_ok_when_billing_signing_configured(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(hermes, "billing_signing_ready", lambda: True)
    resp = asyncio.run(hermes.ready())
    assert resp["status"] == "ready"
    assert asyncio.run(hermes.health())["ready"] is True
