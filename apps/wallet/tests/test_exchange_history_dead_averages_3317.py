"""Pins for #3317 — GET /v1/exchange/history dead averages path.

``price_history`` never had a writer, so the averages branch was dead code
serving fabricated constants (``ait_usd: 1.0`` — AIT is modeled at €0.25,
not $1), a latent ``float × Decimal`` TypeError if rows ever existed, and
a 200 ``success: false`` on fetch failure. The branch and the dead
``bridge_db_prices`` helpers are deleted; the route now returns current
rates only and answers 502 when the rate fetch fails.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

import wallet_app.bridge.price_api as price_api
from wallet_app.bridge.bridge_db import _connect_db, init_db


@pytest.fixture
def bridge_db(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield str(db_path)


@pytest.fixture
def client(bridge_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from wallet_app.bridge.bridge_routes import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _rates() -> dict:
    return {
        "success": True,
        "eth_usd": Decimal("3000"),
        "eth_eur": Decimal("2800"),
        "ait_usd": Decimal("0.27"),
        "ait_eur": Decimal("0.25"),
        "eth_ait_rate_usd": Decimal("11111"),
        "eth_ait_rate_eur": Decimal("11200"),
        "timestamp": "2026-11-30T00:00:00+00:00",
    }


def _seed_price_history() -> None:
    conn = _connect_db()
    conn.execute(
        "INSERT INTO price_history (eth_usd_price, eth_eur_price, exchange_rate_usd, exchange_rate_eur) VALUES (?, ?, ?, ?)",
        (Decimal("2900"), Decimal("2700"), Decimal("10000"), Decimal("10500")),
    )
    conn.commit()
    conn.close()


class TestExchangeHistory:
    def test_fetch_failure_is_502_not_200_success_false(self, client, monkeypatch):
        """A dead price feed must surface as an error status, not a 200
        body with success:false that clients can mistake for data."""

        async def _fail():
            return {"success": False, "error": "Failed to fetch ETH prices"}

        monkeypatch.setattr(price_api, "get_exchange_rate", _fail)

        resp = client.get("/v1/exchange/history")

        assert resp.status_code == 502

    def test_response_carries_no_fabricated_averages(self, client, monkeypatch):
        """The averages block (ait_usd=1.0 constants, change_vs_average)
        must be gone even when price_history is empty."""

        async def _ok():
            return _rates()

        monkeypatch.setattr(price_api, "get_exchange_rate", _ok)

        resp = client.get("/v1/exchange/history")

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "averages" not in body
        assert "change_vs_average" not in body
        assert body["current"]["success"] is True
        assert float(body["current"]["eth_usd"]) == pytest.approx(3000)

    def test_seeded_history_rows_do_not_500(self, client, bridge_db, monkeypatch):
        """If price_history ever holds rows the route must not fall into the
        deleted float×Decimal averages maths — it serves current rates only."""
        _seed_price_history()

        async def _ok():
            return _rates()

        monkeypatch.setattr(price_api, "get_exchange_rate", _ok)

        resp = client.get("/v1/exchange/history")

        assert resp.status_code == 200
        assert "averages" not in resp.json()
