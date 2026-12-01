"""#3313 pin: the sell lane must resolve AIT/USD through the same EUR-anchored
inputs as every other bridge lane.

``compute_sell_quote`` fetched fresh ETH/USD **and** ETH/EUR but passed only
the USD leg into ``calculate_eth_amount``, which then called
``_ait_usd_price(eth_usd, None)`` — dropping the ``AIT_EUR_FIXED_PRICE`` /
€0.25-reference anchor and pricing AIT off ``AIT_USD_FIXED_PRICE`` /
``AIT_USD_PRICE`` / the flat $0.25 fallback instead. These tests pin that the
sell quote's ``ait_usd`` equals the EUR-anchored resolution and agrees with
the fetch-both-prices lane.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from wallet_app.bridge import price_api
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.sell_escrow_settlement import compute_sell_quote


def _coro(value: Any):
    async def _inner():
        return value

    return _inner()


@pytest.fixture
def eur_anchor_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AIT_EUR_FIXED_PRICE", "0.30")
    monkeypatch.delenv("AIT_USD_FIXED_PRICE", raising=False)
    monkeypatch.delenv("AIT_USD_PRICE", raising=False)
    monkeypatch.delenv("ETH_USD_FIXED_PRICE", raising=False)
    monkeypatch.delenv("ETH_EUR_FIXED_PRICE", raising=False)


@pytest.mark.asyncio
async def test_sell_quote_uses_eur_anchor(eur_anchor_env, monkeypatch: pytest.MonkeyPatch):
    feed = {
        "usd": Decimal("3000"),
        "eur": Decimal("2800"),
        "feed_age_seconds": 10.0,
        "feed_source": "oracle",
    }
    monkeypatch.setattr(sellmon, "get_eth_prices_fresh", lambda: _coro(feed))

    quote = await compute_sell_quote(Decimal("100"))

    assert quote is not None
    expected_ait_usd = price_api._ait_usd_price(Decimal("3000"), Decimal("2800"))
    dropped_anchor_ait_usd = price_api._ait_usd_price(Decimal("3000"), None)
    assert expected_ait_usd != dropped_anchor_ait_usd
    assert quote["ait_usd"] == expected_ait_usd


@pytest.mark.asyncio
async def test_sell_quote_agrees_with_fetch_both_lane(eur_anchor_env, monkeypatch: pytest.MonkeyPatch):
    feed = {"usd": Decimal("3000"), "eur": Decimal("2800")}
    monkeypatch.setattr(
        sellmon,
        "get_eth_prices_fresh",
        lambda: _coro({**feed, "feed_age_seconds": 0.0, "feed_source": "env"}),
    )
    monkeypatch.setattr(
        price_api,
        "get_eth_prices_fresh",
        lambda: _coro({**feed, "feed_age_seconds": 0.0, "feed_source": "env"}),
    )

    quote = await compute_sell_quote(Decimal("100"))
    lane_estimate = await price_api.calculate_eth_amount(Decimal("100"))

    assert quote is not None and lane_estimate is not None
    assert quote["ait_usd"] == lane_estimate["ait_usd"]
    assert quote["eth_amount"] == lane_estimate["amount_eth"]
