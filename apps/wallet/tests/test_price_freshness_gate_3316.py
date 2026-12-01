"""Pins for #3316 — one freshness gate for every ETH-paying lane.

``calculate_eth_amount`` (withdrawal releases + estimates) and
``calculate_ait_amount`` (deposit minting + estimates) used to price off
``get_eth_prices()``, which accepts whatever the oracle returns — up to the
Chainlink bound of 72 h — while the sell lane refuses anything older than
BRIDGE_PRICE_MAX_AGE (default 2 h). Both calculators now fetch through
``get_eth_prices_fresh``: a stale feed reads as unavailable, and every
caller already treats ``None`` as transient (monitor retry / route 503).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import wallet_app.bridge.price_api as price_api


def _meta(age: float, source: str = "oracle") -> dict:
    return {
        "usd": Decimal("3000"),
        "eur": Decimal("2800"),
        "feed_age_seconds": age,
        "feed_source": source,
    }


@pytest.fixture(autouse=True)
def _stub_direct_fetch(monkeypatch):
    """Unfixed calculators call ``get_eth_prices`` directly — stub it so the
    mutation check exercises the stale-feed path instead of the real oracle."""
    monkeypatch.setattr(
        price_api,
        "get_eth_prices",
        lambda: _coro({"usd": Decimal("3000"), "eur": Decimal("2800")}),
    )


@pytest.fixture
def stale_feed(monkeypatch):
    """A feed far older than BRIDGE_PRICE_MAX_AGE (default 7200 s)."""
    monkeypatch.setattr(price_api, "get_eth_prices_meta", lambda: _coro(_meta(99999)))
    monkeypatch.setenv("BRIDGE_PRICE_MAX_AGE", "7200")


@pytest.fixture
def fresh_feed(monkeypatch):
    monkeypatch.setattr(price_api, "get_eth_prices_meta", lambda: _coro(_meta(60)))
    monkeypatch.setenv("BRIDGE_PRICE_MAX_AGE", "7200")


async def _coro(value):
    return value


class TestStaleFeedRefused:
    @pytest.mark.asyncio
    async def test_withdrawal_pricing_refuses_stale_feed(self, stale_feed):
        """calculate_eth_amount -> None on a stale feed: the withdraw monitor
        logs 'error' and retries next poll instead of releasing ETH off a
        dead price."""
        assert await price_api.calculate_eth_amount(Decimal("10")) is None

    @pytest.mark.asyncio
    async def test_deposit_pricing_refuses_stale_feed(self, stale_feed):
        """calculate_ait_amount -> None on a stale feed: the deposit monitor
        holds the scan cursor (#3311) and retries instead of minting AIT off
        a dead price."""
        assert await price_api.calculate_ait_amount(Decimal("1")) is None


class TestFreshFeedStillPrices:
    @pytest.mark.asyncio
    async def test_withdrawal_pricing_accepts_fresh_feed(self, fresh_feed):
        estimate = await price_api.calculate_eth_amount(Decimal("10"))
        assert estimate is not None
        assert estimate["eth_usd"] == Decimal("3000")

    @pytest.mark.asyncio
    async def test_deposit_pricing_accepts_fresh_feed(self, fresh_feed):
        assert await price_api.calculate_ait_amount(Decimal("1")) is not None

    @pytest.mark.asyncio
    async def test_env_pinned_price_is_never_stale(self, monkeypatch):
        """feed_source='env' is an operator pin — age is irrelevant, matching
        get_eth_prices_fresh's contract."""
        monkeypatch.setattr(price_api, "get_eth_prices_meta", lambda: _coro(_meta(10**9, source="env")))
        monkeypatch.setenv("BRIDGE_PRICE_MAX_AGE", "7200")
        assert await price_api.calculate_eth_amount(Decimal("10")) is not None
