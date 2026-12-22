"""#5010 pins — the withdraw routes must refuse while the lane is off.

AUDIT-WALLET-WITHDRAW-LANE-OFF-STILL-BURNS-1: with BRIDGE_WITHDRAW_ENABLED
off (the default since #3339), /withdraw/estimate, /withdraw/build and
/withdraw/submit never checked the flag — the user signs, submits, the AIT
burns on chain, and the disabled monitor never records or services the row.
The routes answer 503 and /v1/bridge/status surfaces the lane state.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from eth_utils import to_checksum_address
from fastapi import FastAPI
from fastapi.testclient import TestClient

import wallet_app.bridge.bridge_routes as br
from wallet_app.bridge.bridge_db import init_db


@pytest.fixture
def bridge_db(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield str(db_path)


@pytest.fixture
def client(bridge_db):
    app = FastAPI()
    app.include_router(br.router)
    return TestClient(app, raise_server_exceptions=False)


def _addr(ch: str) -> str:
    return to_checksum_address("0x" + ch * 40)


def _lane_off(monkeypatch):
    monkeypatch.delenv("BRIDGE_WITHDRAW_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_ENABLED", raising=False)


def _lane_on(monkeypatch):
    monkeypatch.setenv("BRIDGE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_WITHDRAW_ENABLED", "true")


class TestWithdrawLaneGate:
    @pytest.mark.parametrize("route", ["estimate", "build", "submit"])
    def test_routes_503_when_lane_off(self, client, monkeypatch, route):
        """Default-off (the live hub posture): all three endpoints refuse
        BEFORE touching validation, rates, or the chain."""
        _lane_off(monkeypatch)
        body = {
            "estimate": {"ait_amount": "10", "eth_address": _addr("b")},
            "build": {"ait_amount": "10", "eth_address": _addr("c"), "from_address": _addr("d")},
            "submit": {"signed_tx": {"type": "BRIDGE_WITHDRAW"}},
        }[route]
        resp = client.post(f"/v1/bridge/withdraw/{route}", json=body)
        assert resp.status_code == 503
        assert "disabled" in resp.json()["detail"].lower()

    def test_off_even_when_body_is_valid_and_rates_would_answer(self, client, monkeypatch):
        """The burn path exactly as the auditor reproduced it — valid body,
        rates available — must still refuse: nothing may be estimated,
        built, or relayed while the monitor is off."""
        _lane_off(monkeypatch)

        async def _est(ait):
            return {
                "amount_eth": Decimal("0.01"),
                "fee_ait": Decimal("0.05"),
                "net_ait": Decimal("9.95"),
                "eth_usd": Decimal("3000"),
                "ait_usd": Decimal("0.27"),
            }

        monkeypatch.setattr(br, "calculate_eth_amount", _est)
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": "10", "eth_address": _addr("b")})
        assert resp.status_code == 503

    def test_503_when_bridge_enabled_but_withdraw_flag_off(self, client, monkeypatch):
        """The withdraw lane needs BOTH flags — BRIDGE_ENABLED alone (the
        deposit lane's posture on hub) must not open it."""
        monkeypatch.setenv("BRIDGE_ENABLED", "true")
        monkeypatch.delenv("BRIDGE_WITHDRAW_ENABLED", raising=False)
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": "10", "eth_address": _addr("b")})
        assert resp.status_code == 503

    def test_503_when_withdraw_flag_on_but_bridge_off(self, client, monkeypatch):
        monkeypatch.setenv("BRIDGE_WITHDRAW_ENABLED", "true")
        monkeypatch.delenv("BRIDGE_ENABLED", raising=False)
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": "10", "eth_address": _addr("b")})
        assert resp.status_code == 503

    def test_estimate_answers_when_lane_on(self, client, monkeypatch):
        """Control: the lane-on path is unchanged."""
        _lane_on(monkeypatch)

        async def _est(ait):
            return {
                "amount_eth": Decimal("0.01"),
                "fee_ait": Decimal("0.05"),
                "net_ait": Decimal("9.95"),
                "eth_usd": Decimal("3000"),
                "ait_usd": Decimal("0.27"),
            }

        monkeypatch.setattr(br, "calculate_eth_amount", _est)
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": "10", "eth_address": _addr("b")})
        assert resp.status_code == 200
        assert resp.json()["eth_amount"] == "0.01"

    def test_validation_still_applies_when_lane_on(self, client, monkeypatch):
        """Lane-on keeps every existing validation — a bad amount still 400s."""
        _lane_on(monkeypatch)
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": "NaN", "eth_address": _addr("b")})
        assert resp.status_code == 400


class TestWithdrawLaneStatusSurface:
    def test_status_reports_withdraw_lane_off(self, client, monkeypatch):
        _lane_off(monkeypatch)
        resp = client.get("/v1/bridge/status")
        assert resp.status_code == 200
        assert resp.json()["withdraw_enabled"] is False

    def test_status_reports_withdraw_lane_on(self, client, monkeypatch):
        _lane_on(monkeypatch)
        resp = client.get("/v1/bridge/status")
        assert resp.status_code == 200
        assert resp.json()["withdraw_enabled"] is True
