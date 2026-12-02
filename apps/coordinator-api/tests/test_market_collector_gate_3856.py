"""Regression pins for #3856 (MEM-MARKETCOLLECTOR-GATE-1).

``GET /v1/market/pricing/{model}`` is unauthenticated and used to trigger the
lazy ``get_market_collector`` singleton, whose ``initialize()`` spawns ~10
background asyncio loops plus a localhost WebSocket server for the process
lifetime — one request permanently grew coordinator-api's footprint. The
collector is now gated behind ``MARKET_DATA_COLLECTOR_ENABLED`` (default off;
the endpoint answers with ``market_analysis: null`` when disabled), and the
GPURegistry substring scan carries a LIMIT.
"""

from __future__ import annotations

import importlib
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from sqlalchemy import event

from coordinator_api.config import settings
from coordinator_api.contexts.market.domain.gpu_market import GPURegistry
from coordinator_api.contexts.market.routers.market_gpu import get_pricing_engine
from coordinator_api.main import app

# routers/__init__ re-exports ``market_gpu`` as the APIRouter object, shadowing
# the submodule attribute — resolve the module explicitly for monkeypatching.
market_gpu = importlib.import_module("coordinator_api.contexts.market.routers.market_gpu")

MODEL = "NVIDIA GeForce RTX 4060 Ti"


@pytest.fixture
def fake_pricing_engine():
    """Fail the dynamic pricer closed so the endpoint falls back to listing price."""

    async def _fake_price(**kwargs):
        return SimpleNamespace(
            recommended_price=Decimal("0.05"),
            confidence_score=0.9,
            price_trend=SimpleNamespace(value="stable"),
            reasoning=["test"],
        )

    engine = type("FakeEngine", (), {"calculate_dynamic_price": staticmethod(_fake_price)})()
    app.dependency_overrides[get_pricing_engine] = lambda: engine
    yield engine
    app.dependency_overrides.pop(get_pricing_engine, None)


def _seed_gpu(db_session) -> None:
    db_session.add(
        GPURegistry(
            miner_id="miner-3856",
            model=MODEL,
            memory_gb=16,
            cuda_version="8.9",
            region="us_west",
            price_per_hour=Decimal("0.05"),
            status="available",
            capabilities=[],
        )
    )
    db_session.commit()


@pytest.mark.unit
def test_pricing_endpoint_does_not_construct_collector_by_default(client, db_session, monkeypatch, fake_pricing_engine):
    """#3856: with the flag off (the default), the unauthenticated pricing GET
    must not instantiate MarketDataCollector at all — no loops, no WebSocket
    server."""
    monkeypatch.setattr(settings, "market_data_collector_enabled", False)

    constructed: list[object] = []

    class _BoomCollector:
        def __init__(self, config):  # pragma: no cover - must never run
            constructed.append(config)
            raise AssertionError("MarketDataCollector constructed while gate is off")

    monkeypatch.setattr(market_gpu, "MarketDataCollector", _BoomCollector)
    _seed_gpu(db_session)

    resp = client.get(f"/v1/market/pricing/{quote(MODEL)}")
    assert resp.status_code == 200, resp.text
    assert constructed == []
    assert resp.json()["market_analysis"] is None


@pytest.mark.unit
def test_pricing_endpoint_uses_collector_when_enabled(client, db_session, monkeypatch, fake_pricing_engine):
    """#3856: opting in via MARKET_DATA_COLLECTOR_ENABLED restores the
    collector-backed market_analysis path."""
    monkeypatch.setattr(settings, "market_data_collector_enabled", True)

    instances: list[object] = []

    class _FakeCollector:
        def __init__(self, config):
            self.config = config
            self.initialized = False
            instances.append(self)

        async def initialize(self):
            self.initialized = True

        async def get_aggregated_data(self, resource_type, region="global"):
            return None

    monkeypatch.setattr(market_gpu, "MarketDataCollector", _FakeCollector)
    _seed_gpu(db_session)

    resp = client.get(f"/v1/market/pricing/{quote(MODEL)}")
    assert resp.status_code == 200, resp.text
    assert len(instances) == 1
    assert instances[0].initialized is True


@pytest.mark.unit
def test_pricing_gpu_scan_is_limited(client, db_session, monkeypatch, fake_pricing_engine, db_engine):
    """#3856: the GPURegistry substring scan must carry a LIMIT — an
    unauthenticated model string cannot materialize the whole registry."""
    monkeypatch.setattr(settings, "market_data_collector_enabled", False)
    _seed_gpu(db_session)

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", _capture)
    try:
        resp = client.get(f"/v1/market/pricing/{quote(MODEL)}")
    finally:
        event.remove(db_engine, "before_cursor_execute", _capture)

    assert resp.status_code == 200, resp.text
    registry_selects = [s for s in statements if "gpu_registry" in s and s.lstrip().upper().startswith("SELECT")]
    assert registry_selects, "expected the pricing GPURegistry scan in the captured SQL"
    for stmt in registry_selects:
        assert "LIMIT" in stmt.upper(), stmt
