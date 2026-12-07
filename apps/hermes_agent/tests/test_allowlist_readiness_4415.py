"""Pins for AUDIT-LAND-SHOP-GATE-EMPTY-ALLOWLIST-FAILS-SILENT-1 (#4415).

An empty SHOP_GATE_SERVICE_TYPES 403s every gated call, so no paid /run
can succeed — /ready must name ``service_types_allowlist`` and /health's
ready flag must reflect it, alongside the #3777 config checks.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import aitbc.shop_gate as shop_gate

_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"
_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_4415", _MAIN_PATH)
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_4415"] = hermes
_spec.loader.exec_module(hermes)


def _configure(monkeypatch):
    """Fully-working paid-run config except the allowlist under test."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", "/bin/hermes")
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", "/bin/hermes-python")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "shop/model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "shopprov")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "web,memory")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "_HERMES_RUN_API_KEY", "")
    # #4416: signing path configured — covered by
    # test_billing_signing_readiness_4416.py.
    monkeypatch.setattr(hermes, "billing_signing_ready", lambda: True)


def test_ready_503_names_empty_allowlist(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset())
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert "service_types_allowlist" in json.loads(resp.body)["failed_checks"]
    assert asyncio.run(hermes.health())["ready"] is False


def test_ready_ok_when_allowlist_configured(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"hermes"}))
    resp = asyncio.run(hermes.ready())
    assert resp["status"] == "ready"
    assert asyncio.run(hermes.health())["ready"] is True
