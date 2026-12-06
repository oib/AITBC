"""#4343: POST /v1/oracle/price semantics — a bounded cache entry, not an override.

The route was documented as "overriding automated price feeds" while the
implementation wrote a ``manual``-source entry into the same 300s-bounded
cache the feeds use: served for ``max_age_seconds``, then upstream
resumes (or the pair answers missing), and lost on restart.

Decision (owner): correct the documentation rather than build a
persistent operator-expiry override — the admin price is a debugging /
manual-entry surface, and a persistent settlement-price override is a
feature with no consumer. These pins lock the actual semantics so the
docs can't drift again.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from coordinator_api.contexts.blockchain.services.oracle_service import (
    AggregatedPriceFeed,
    PriceData,
    PriceSource,
)


def _upstream_price(pair: str = "ETH/USD") -> PriceData:
    return PriceData(
        pair=pair,
        price=Decimal("3100"),
        source=PriceSource.aggregated,
        timestamp=datetime.now(UTC),
        confidence=0.9,
    )


@pytest.mark.asyncio
async def test_manual_price_served_within_window():
    feed = AggregatedPriceFeed()
    feed.set_manual_price("ETH/USD", Decimal("3000"))
    price = await feed.get_price("ETH/USD")  # default max_age_seconds=300
    assert price is not None
    assert price.price == Decimal("3000")
    assert price.source == PriceSource.manual


@pytest.mark.asyncio
async def test_upstream_resumes_after_window():
    """Past max_age the manual entry is replaced by the upstream fetch —
    it does not pin the price."""
    feed = AggregatedPriceFeed()
    feed.set_manual_price("ETH/USD", Decimal("3000"))
    feed._last_update["ETH/USD"] = datetime.now(UTC) - timedelta(seconds=301)
    feed._fetch_price = AsyncMock(return_value=_upstream_price())  # type: ignore[method-assign]
    price = await feed.get_price("ETH/USD")
    assert price is not None
    assert price.price == Decimal("3100")
    assert price.source == PriceSource.aggregated


@pytest.mark.asyncio
async def test_stale_manual_not_served_when_upstream_dead():
    """Past max_age with upstream failing, the pair answers missing —
    the manual entry is not silently served stale."""
    feed = AggregatedPriceFeed()
    feed.set_manual_price("ETH/USD", Decimal("3000"))
    feed._last_update["ETH/USD"] = datetime.now(UTC) - timedelta(seconds=301)
    feed._fetch_price = AsyncMock(return_value=None)  # type: ignore[method-assign]
    assert await feed.get_price("ETH/USD") is None


@pytest.mark.asyncio
async def test_manual_entry_is_process_local():
    """A fresh feed has no memory of a manual price — restart drops it."""
    feed = AggregatedPriceFeed()
    feed.set_manual_price("ETH/USD", Decimal("3000"))
    fresh = AggregatedPriceFeed()
    fresh._fetch_price = AsyncMock(return_value=None)  # type: ignore[method-assign]
    assert await fresh.get_price("ETH/USD") is None
