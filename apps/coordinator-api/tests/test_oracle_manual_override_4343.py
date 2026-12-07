"""#4343: a manual oracle price is an operator override, not a cache entry.

Before the fix ``POST /v1/oracle/price`` wrote into the same 300 s fetch
cache the freshness logic uses, so the documented "overrides automated
price feeds" lasted five minutes — then the upstream price replaced it (or
the pair answered 404, e.g. AITBC/USD which has no upstream at all) — and
a restart dropped it entirely.

Pins:
- A manual override is served ahead of upstream regardless of age.
- An expired override falls back to the normal fetch path.
- ``OracleService.set_price`` persists the override and a fresh service
  instance hydrates it (restart survival) via the injected store.
- ``ttl_seconds`` is validated at the edge (60 s – 30 d).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from coordinator_api.contexts.blockchain.services.oracle_service import (
    AggregatedPriceFeed,
    OracleService,
    PriceData,
    PriceSource,
    _ManualOverride,
)


class _FakeStore:
    """Minimal RedisStateManager stand-in: docs per namespace, TTL ignored."""

    def __init__(self) -> None:
        self.docs_by_ns: dict[str, dict[str, dict]] = {}

    async def set_doc(self, namespace: str, key: str, value: dict, ttl: int | None = None) -> None:
        self.docs_by_ns.setdefault(namespace, {})[key] = value

    async def docs(self, namespace: str) -> dict[str, dict]:
        return dict(self.docs_by_ns.get(namespace, {}))


def _upstream_price() -> PriceData:
    return PriceData(
        pair="ETH/USD",
        price=Decimal("3500"),
        source=PriceSource.aggregated,
        timestamp=datetime.now(UTC),
        confidence=0.9,
    )


class TestOverrideServedAheadOfUpstream:
    @pytest.mark.asyncio
    async def test_override_wins_over_upstream_past_300s_window(self, monkeypatch):
        """The old code let upstream reclaim the pair after max_age_seconds;
        the override must keep winning until its own expiry."""
        feed = AggregatedPriceFeed()
        feed.set_manual_price("ETH/USD", Decimal("3000"), ttl_seconds=3600)
        monkeypatch.setattr(feed, "_fetch_price", AsyncMock(return_value=_upstream_price()))
        # max_age_seconds=1 would have expired the old cache entry instantly.
        price = await feed.get_price("ETH/USD", max_age_seconds=1)
        assert price is not None
        assert price.price == Decimal("3000")
        assert price.source == PriceSource.manual
        feed._fetch_price.assert_not_called()

    @pytest.mark.asyncio
    async def test_unmapped_pair_with_override_is_served(self, monkeypatch):
        """AITBC/USD has no upstream — a manual override is the only price."""
        feed = AggregatedPriceFeed()
        feed.set_manual_price("AITBC/USD", Decimal("0.05"), ttl_seconds=3600)
        monkeypatch.setattr(feed, "_fetch_price", AsyncMock(return_value=None))
        price = await feed.get_price("AITBC/USD", max_age_seconds=1)
        assert price is not None
        assert price.price == Decimal("0.05")

    @pytest.mark.asyncio
    async def test_expired_override_falls_back_to_fetch(self, monkeypatch):
        feed = AggregatedPriceFeed()
        feed.set_manual_price("ETH/USD", Decimal("3000"), ttl_seconds=3600)
        feed._manual_overrides["ETH/USD"].expires_at = datetime.now(UTC) - timedelta(seconds=1)
        monkeypatch.setattr(feed, "_fetch_price", AsyncMock(return_value=_upstream_price()))
        price = await feed.get_price("ETH/USD", max_age_seconds=300)
        assert price is not None
        assert price.price == Decimal("3500")
        assert price.source == PriceSource.aggregated
        assert "ETH/USD" not in feed._manual_overrides

    @pytest.mark.asyncio
    async def test_get_all_prices_includes_live_override(self, monkeypatch):
        feed = AggregatedPriceFeed()
        feed.set_manual_price("CUSTOM/USD", Decimal("42"), ttl_seconds=3600)
        feed._manual_overrides["DEAD/USD"] = _ManualOverride(
            pair="DEAD/USD",
            price=Decimal("1"),
            confidence=1.0,
            set_at=datetime.now(UTC) - timedelta(days=2),
            expires_at=datetime.now(UTC) - timedelta(days=1),
        )
        # Keep the fixed-pair fetch loop hermetic — upstream returns nothing.
        monkeypatch.setattr(feed, "_fetch_from_api", AsyncMock(return_value=None))
        prices = await feed.get_all_prices()
        assert prices["CUSTOM/USD"].price == Decimal("42")
        assert "DEAD/USD" not in prices


class TestPersistence:
    @pytest.mark.asyncio
    async def test_override_persisted_and_rehydrated(self, monkeypatch):
        """Restart survival: set_price writes the store; a fresh OracleService
        hydrates the override from docs()."""
        store = _FakeStore()
        svc = OracleService()
        svc._store = store
        monkeypatch.setattr(svc.feed, "_fetch_from_api", AsyncMock(return_value=None))

        data = await svc.set_price("RESTART/USD", Decimal("7.5"), confidence=0.8, ttl_seconds=7200)
        assert data["source"] == "manual"
        assert "RESTART/USD" in store.docs_by_ns["oracle_manual_price"]

        # Fresh service instance = post-restart process.
        svc2 = OracleService()
        svc2._store = store
        monkeypatch.setattr(svc2.feed, "_fetch_from_api", AsyncMock(return_value=None))
        got = await svc2.get_price("RESTART/USD")
        assert got is not None
        assert got["source"] == "manual"
        assert Decimal(str(got["price"])) == Decimal("7.5")

    @pytest.mark.asyncio
    async def test_expired_persisted_override_not_rehydrated(self):
        store = _FakeStore()
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        store.docs_by_ns["oracle_manual_price"] = {
            "OLD/USD": {
                "price": "1",
                "confidence": 1.0,
                "set_at": past,
                "expires_at": past,
            }
        }
        svc = OracleService()
        svc._store = store
        got = await svc.get_price("OLD/USD")
        assert got is None

    @pytest.mark.asyncio
    async def test_malformed_persisted_doc_dropped(self):
        store = _FakeStore()
        store.docs_by_ns["oracle_manual_price"] = {"BAD/USD": {"price": "not-a-number"}}
        svc = OracleService()
        svc._store = store
        assert await svc.get_price("BAD/USD") is None


class TestTtlValidation:
    @pytest.mark.parametrize("bad", [0, 30, -5, 30 * 24 * 3600 + 1])
    def test_set_manual_price_rejects_out_of_range_ttl(self, bad):
        feed = AggregatedPriceFeed()
        with pytest.raises(ValueError, match="ttl_seconds"):
            feed.set_manual_price("ETH/USD", Decimal("3000"), ttl_seconds=bad)
        assert "ETH/USD" not in feed._manual_overrides

    @pytest.mark.parametrize("bad", [0, 30, 30 * 24 * 3600 + 1])
    def test_route_rejects_out_of_range_ttl(self, client, bad):
        from aitbc.auth import create_access_token

        headers = {"Authorization": f"Bearer {create_access_token('admin-oracle-4343', 'admin')}"}
        resp = client.post(
            "/v1/oracle/price",
            json={"pair": "ETH/USD", "price": "3000", "ttl_seconds": bad},
            headers=headers,
        )
        assert resp.status_code == 422
