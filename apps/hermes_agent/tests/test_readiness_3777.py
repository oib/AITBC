"""Pins for AUDIT-HE-HEALTHY-BUT-EVERY-PAID-RUN-REFUSED-1 (#3777).

/hermes reported healthy while every paid run was guaranteed to fail:
no model/provider configured (503 inside _build_command), an invalid
README toolsets example, or a set HERMES_RUN_API_KEY (401 for every
market buyer, who only ever presents the per-job X-Access-* triple).

Desired behaviour: /ready runs the same configuration checks /run does
and answers 503 naming the failed checks; /health's ready field reflects
the same set; a fully configured service answers ready.
"""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import aitbc.shop_gate as shop_gate

_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3777", _MAIN_PATH)
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3777"] = hermes
_spec.loader.exec_module(hermes)


def _configure(monkeypatch, **over):
    """Put the module into a fully-working paid-run configuration."""
    monkeypatch.setattr(hermes, "_HERMES_PATH", "/bin/hermes")
    monkeypatch.setattr(hermes, "_HERMES_PYTHON", "/bin/hermes-python")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_MODEL", "shop/model")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_PROVIDER", "shopprov")
    monkeypatch.setattr(hermes, "_HERMES_DEFAULT_TOOLSETS", "web,memory")
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_MODELS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_PROVIDERS", [])
    monkeypatch.setattr(hermes, "_HERMES_ALLOWED_TOOLSETS", [])
    monkeypatch.setattr(hermes, "_HERMES_RUN_API_KEY", "")
    # #4415: a configured paid gate — the allowlist check is covered by
    # test_allowlist_readiness_4415.py.
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"hermes"}))
    # #4416: signing path configured — covered by
    # test_billing_signing_readiness_4416.py.
    monkeypatch.setattr(hermes, "billing_signing_ready", lambda: True)
    for key, value in over.items():
        monkeypatch.setattr(hermes, key, value)


def test_ready_ok_when_fully_configured(monkeypatch):
    _configure(monkeypatch)
    resp = asyncio.run(hermes.ready())
    assert resp["status"] == "ready"


def test_ready_503_lists_missing_model_provider_toolsets(monkeypatch):
    _configure(
        monkeypatch,
        _HERMES_DEFAULT_MODEL="",
        _HERMES_DEFAULT_PROVIDER="",
        _HERMES_DEFAULT_TOOLSETS="",
    )
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert set(json.loads(resp.body)["failed_checks"]) == {"models", "providers", "toolsets"}


def test_ready_503_when_binary_missing(monkeypatch):
    _configure(monkeypatch, _HERMES_PATH=None)
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert b"hermes_binary" in resp.body


def test_ready_503_when_python_missing(monkeypatch):
    """#3779 made the hermes-cli-capable interpreter a hard /run dependency."""
    _configure(monkeypatch, _HERMES_PYTHON=None)
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert b"hermes_python" in resp.body


def test_ready_503_when_run_api_key_set(monkeypatch):
    """A set HERMES_RUN_API_KEY refuses every market buyer (they present
    X-Access-Key/Secret/Job-Id, never a shop-local key) — no paid run can
    succeed, so readiness must say so instead of staying silently ok."""
    _configure(monkeypatch, _HERMES_RUN_API_KEY="s3cret")
    resp = asyncio.run(hermes.ready())
    assert resp.status_code == 503
    assert b"run_api_key" in resp.body


def test_health_ready_field_reflects_config(monkeypatch):
    _configure(monkeypatch)
    assert asyncio.run(hermes.health())["ready"] is True
    _configure(monkeypatch, _HERMES_RUN_API_KEY="s3cret")
    assert asyncio.run(hermes.health())["ready"] is False
