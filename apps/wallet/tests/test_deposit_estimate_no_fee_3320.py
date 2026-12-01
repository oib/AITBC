"""Pins for #3320 — deposit estimate phantom fee.

The ETH→AIT deposit path charges no bridge fee (the payout credits the
gross ETH-derived AIT), but POST /v1/bridge/deposit and GET
/v1/bridge/estimate advertised fee_eth/net_eth computed from
BRIDGE_FEE_RATE, and the website rendered "Bridge fee (0.5%)"/"Net ETH".
The fee is real only on the AIT→ETH withdrawal side (apply_bridge_fee),
so the deposit estimate must not claim it.
"""

from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wallet_app.bridge.bridge_routes import bridge_router

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AIT_ADDRESS = "0x" + "ab" * 20


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ETH_WALLET_ADDRESS", "0x" + "aa" * 20)
    monkeypatch.setenv("MIN_ETH_DEPOSIT", "0.001")
    monkeypatch.setenv("BRIDGE_FEE_RATE", "0.5")  # absurd on purpose
    app = FastAPI()
    app.include_router(bridge_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _stub_pricing(monkeypatch):
    async def fake_ait(eth_amount):
        return Decimal("100")

    async def fake_rate():
        return {"success": True, "eth_usd": "3000", "ait_usd": "1"}

    monkeypatch.setattr("wallet_app.bridge.bridge_routes.calculate_ait_amount", fake_ait)
    monkeypatch.setattr("wallet_app.bridge.bridge_routes.get_exchange_rate", fake_rate)
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_routes._kick_for_ip",
        lambda ip: {"kicked": False},
    )
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_routes.validate_address_strict",
        lambda a: a,
    )


def test_estimate_has_no_fee_fields(client):
    resp = client.get(
        "/v1/bridge/estimate",
        params={"eth_amount": "0.01", "ait_address": _AIT_ADDRESS},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "fee_eth" not in body
    assert "net_eth" not in body
    assert body["eth_amount"] == "0.01"
    assert body["ait_amount"] == "100"


def test_deposit_estimate_has_no_fee_fields(client):
    resp = client.post(
        "/v1/bridge/deposit",
        json={"eth_amount": "0.01", "ait_address": _AIT_ADDRESS},
    )
    assert resp.status_code == 200
    estimate = resp.json()["estimate"]
    assert "fee_eth" not in estimate
    assert "net_eth" not in estimate
    assert estimate["eth_amount"] == "0.01"
    assert estimate["estimated_ait_amount"] == "100"


def test_fee_rate_env_does_not_leak_into_estimate(client, monkeypatch):
    """BRIDGE_FEE_RATE=0.5 must not change the deposit estimate at all."""
    monkeypatch.setenv("BRIDGE_FEE_RATE", "0.9")
    resp = client.get(
        "/v1/bridge/estimate",
        params={"eth_amount": "0.01", "ait_address": _AIT_ADDRESS},
    )
    assert resp.status_code == 200
    assert resp.json()["ait_amount"] == "100"


def test_status_still_reports_configured_fee_rate(client):
    """/v1/bridge/status keeps fee_rate — it documents the real
    AIT→ETH withdrawal fee, not the deposit path."""
    resp = client.get("/v1/bridge/status")
    assert resp.status_code == 200
    assert resp.json()["fee_rate"] == 0.5


def test_wallet_routes_source_has_no_fee_fields():
    src = (_REPO_ROOT / "apps/wallet/src/wallet_app/bridge/bridge_routes.py").read_text()
    assert '"fee_eth"' not in src
    assert '"net_eth"' not in src


def test_exchange_handler_source_has_no_fee_fields():
    handler = _REPO_ROOT / "apps/exchange/simple_exchange/handlers/bridge.py"
    if not handler.exists():
        # #3234 removed the dead exchange bridge surface entirely — the
        # phantom-fee surface is vacuously absent.
        return
    src = handler.read_text()
    assert '"fee_eth"' not in src
    assert '"net_eth"' not in src


def test_website_has_no_fee_display():
    html = (_REPO_ROOT / "website/exchange.html").read_text()
    js = (_REPO_ROOT / "website/exchange.js").read_text()
    assert "fee-eth" not in html
    assert "net-eth" not in html
    assert "Bridge fee" not in html
    assert "fee_eth" not in js
    assert "net_eth" not in js
    assert "fee-eth" not in js
    assert "net-eth" not in js
