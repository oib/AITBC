"""#4937 pin: the coordinator oracle must serve the mesh price pairs.

The bridge consumers (wallet estimate/sell quote, exchange band, monitor
payout) read one coordinator ``/v1/oracle/prices`` snapshot — it has to
carry ETH/USD, ETH/EUR and AIT/USD or the split this row fixes comes back.
``_fetch_from_api`` was USD-only and keyed by full pair; these tests pin
the generalized BASE/{USD,EUR} fetch and the expanded pair list.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from coordinator_api.contexts.blockchain.services.oracle_service import (
    AggregatedPriceFeed,
    PriceSource,
)


class _Resp:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_fetch_eth_eur_uses_eur_vs_currency():
    feed = AggregatedPriceFeed()
    feed._client.get = AsyncMock(return_value=_Resp({"ethereum": {"eur": 2550.5, "eur_24h_change": 0.4}}))
    price = await feed._fetch_from_api("ETH/EUR")
    assert price is not None
    assert price.pair == "ETH/EUR"
    assert price.price == Decimal("2550.5")
    assert price.source == PriceSource.aggregated
    _, kwargs = feed._client.get.call_args
    assert kwargs["params"]["vs_currencies"] == "eur"
    assert kwargs["params"]["ids"] == "ethereum"


@pytest.mark.asyncio
async def test_fetch_ait_usd_maps_aitbc_coin():
    feed = AggregatedPriceFeed()
    feed._client.get = AsyncMock(return_value=_Resp({"aitbc": {"usd": 0.30, "usd_24h_change": 0.1}}))
    price = await feed._fetch_from_api("AIT/USD")
    assert price is not None
    assert price.pair == "AIT/USD"
    assert price.price == Decimal("0.30")
    _, kwargs = feed._client.get.call_args
    assert kwargs["params"]["ids"] == "aitbc"
    assert kwargs["params"]["vs_currencies"] == "usd"


@pytest.mark.asyncio
async def test_fetch_ait_eur_supported():
    feed = AggregatedPriceFeed()
    feed._client.get = AsyncMock(return_value=_Resp({"aitbc": {"eur": 0.26}}))
    price = await feed._fetch_from_api("AIT/EUR")
    assert price is not None
    assert price.price == Decimal("0.26")


@pytest.mark.asyncio
async def test_fetch_aitbc_usd_alias_still_works():
    feed = AggregatedPriceFeed()
    feed._client.get = AsyncMock(return_value=_Resp({"aitbc": {"usd": 0.31}}))
    price = await feed._fetch_from_api("AITBC/USD")
    assert price is not None
    assert price.price == Decimal("0.31")


@pytest.mark.asyncio
async def test_unsupported_quote_returns_none_without_http():
    feed = AggregatedPriceFeed()
    feed._client.get = AsyncMock()
    assert await feed._fetch_from_api("ETH/JPY") is None
    assert await feed._fetch_from_api("ETH") is None
    assert await feed._fetch_from_api("FOO/USD") is None
    feed._client.get.assert_not_called()


@pytest.mark.asyncio
async def test_missing_quote_field_returns_none():
    feed = AggregatedPriceFeed()
    # EUR requested but CoinGecko only answered usd — pair is unusable.
    feed._client.get = AsyncMock(return_value=_Resp({"ethereum": {"usd": 3000.0}}))
    assert await feed._fetch_from_api("ETH/EUR") is None


@pytest.mark.asyncio
async def test_get_all_prices_includes_mesh_pairs():
    """The /v1/oracle/prices bulk endpoint must request the pairs consumers need."""
    feed = AggregatedPriceFeed()
    seen: list[str] = []

    async def fake_get_price(pair, max_age_seconds=300):
        seen.append(pair)
        return None

    feed.get_price = fake_get_price  # type: ignore[method-assign]
    await feed.get_all_prices()
    for pair in ("ETH/USD", "ETH/EUR", "AIT/USD"):
        assert pair in seen, f"{pair} missing from get_all_prices sweep"


@pytest.mark.asyncio
async def test_manual_override_serves_ait_usd_fixture():
    """The fixture arm: an operator-pinned AIT/USD is served ahead of upstream."""
    feed = AggregatedPriceFeed()
    feed.set_manual_price("AIT/USD", Decimal("0.28"), ttl_seconds=3600)
    price = await feed.get_price("AIT/USD", max_age_seconds=300)
    assert price is not None
    assert price.price == Decimal("0.28")
    assert price.source == PriceSource.manual
