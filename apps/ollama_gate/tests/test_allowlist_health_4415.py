"""Pins for AUDIT-LAND-SHOP-GATE-EMPTY-ALLOWLIST-FAILS-SILENT-1 (#4415).

/health answers 503 degraded while SHOP_GATE_SERVICE_TYPES is empty —
every gated call would 403, so the unit must not report healthy.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_spec = importlib.util.spec_from_file_location("aitbc_ollama_gate_main_4415", Path(__file__).resolve().parents[1] / "main.py")
gate = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_ollama_gate_main_4415"] = gate
_spec.loader.exec_module(gate)


@pytest.fixture()
def client():
    with TestClient(gate.app, raise_server_exceptions=False) as c:
        yield c


def _backend_up():
    return patch.object(
        gate,
        "_client",
        SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"version": "0.5.0"}))),
    )


def test_health_degraded_when_allowlist_empty(client, monkeypatch):
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset())
    with _backend_up(), patch.object(gate, "billing_signing_ready", return_value=True):
        resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"


def test_health_healthy_when_allowlist_configured(client, monkeypatch):
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ollama"}))
    with _backend_up(), patch.object(gate, "billing_signing_ready", return_value=True):
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"
