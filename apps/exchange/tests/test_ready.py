"""The exchange's /ready probe reports unready when its database is
unavailable, and adds the settlement-env check while that feature flag is on."""

import json

import pytest

from starlette.responses import Response

from apps.exchange.simple_exchange.main import _dispatch

from .test_idempotent_operations import _request


async def _ready() -> Response:
    return await _dispatch(_request("GET", "/ready"), "GET")


class TestExchangeReadiness:
    @pytest.mark.asyncio
    async def test_ready_when_database_available(self, exchange_db):
        resp = await _ready()
        assert resp.status_code == 200
        body = json.loads(resp.body)
        assert body["status"] == "ready"
        assert body["checks"] == ["database"]

    @pytest.mark.asyncio
    async def test_database_failure_reports_not_ready(self, exchange_db, monkeypatch, tmp_path):
        # A directory is not a sqlite file — connecting to it fails, which is
        # also how a mispointed EXCHANGE_DATABASE_URL breaks in deployment.
        monkeypatch.setenv("EXCHANGE_DATABASE_URL", str(tmp_path))
        resp = await _ready()
        assert resp.status_code == 503
        body = json.loads(resp.body)
        assert body["failed"] == ["database"]
        # The reason stays server-side — /ready is unauthenticated.
        assert "unable to open" not in resp.body.decode()

    @pytest.mark.asyncio
    async def test_api_ready_alias(self, exchange_db):
        resp = await _dispatch(_request("GET", "/api/ready"), "GET")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_settlement_envs_checked_when_enabled(self, exchange_db, monkeypatch):
        # With the settlement flag on, both funding destinations must be
        # configured EIP-55 addresses — readiness surfaces the misconfig
        # instead of refusing every order at placement.
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "true")
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        monkeypatch.delenv("BRIDGE_ETH_ADDRESS", raising=False)
        resp = await _ready()
        assert resp.status_code == 503
        assert "settlement_envs" in json.loads(resp.body)["failed"]

    @pytest.mark.asyncio
    async def test_settlement_envs_pass_when_configured(self, exchange_db, monkeypatch):
        monkeypatch.setenv("EXCHANGE_SETTLEMENT_ENABLED", "true")
        monkeypatch.setenv("AIT_SELL_ESCROW", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed")
        monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359")
        resp = await _ready()
        assert resp.status_code == 200
        assert "settlement_envs" in json.loads(resp.body)["checks"]

    @pytest.mark.asyncio
    async def test_settlement_envs_absent_when_flag_off(self, exchange_db, monkeypatch):
        monkeypatch.delenv("EXCHANGE_SETTLEMENT_ENABLED", raising=False)
        monkeypatch.delenv("AIT_SELL_ESCROW", raising=False)
        monkeypatch.delenv("BRIDGE_ETH_ADDRESS", raising=False)
        resp = await _ready()
        assert resp.status_code == 200
        assert "settlement_envs" not in json.loads(resp.body)["checks"]
