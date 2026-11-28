"""Pins for AUDIT-LIB-VALIDATE-AMOUNT-ACCEPTS-INFINITY-…-1 (#3087).

``SecurityValidator.validate_amount`` accepted ``Infinity``/``NaN``
(``Decimal('Infinity') >= 0`` is True) and ``POST /rpc/market/create``
stored the price verbatim — one signed listing with ``price=inf`` then
broke JSON serialisation of ``GET /rpc/market/listings`` for the whole
7-day TTL. The fix rejects non-finite values at the RPC boundary and
caps the magnitude inside ``validate_amount`` itself.
"""

from __future__ import annotations

import itertools
import json
import math
from decimal import Decimal

import pytest
from eth_keys import keys
from fastapi import HTTPException, Request

from aitbc.security import SecurityValidator
from aitbc_chain.rpc import market as market_mod
from aitbc_chain.rpc.market import MarketCreateRequest, market_create, market_listings


def _req() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("203.0.113.9", 50000)})


@pytest.fixture(autouse=True)
def clean_listings(monkeypatch):
    monkeypatch.setattr(market_mod, "_market_listings", [])
    monkeypatch.setattr(market_mod, "_listing_seq", itertools.count(1))
    yield


@pytest.fixture(autouse=True)
def quiet_events(monkeypatch):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(market_mod, "_publish_offer_event", _noop)
    yield


def _sign(private_key: keys.PrivateKey, payload: dict) -> str:
    from eth_utils import keccak

    message = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return private_key.sign_msg_hash(keccak(message)).to_hex()


def _create_body(seller_key: keys.PrivateKey, **over) -> dict:
    body = {
        "seller_address": seller_key.public_key.to_checksum_address(),
        "item_type": "gpu",
        "price": 10.0,
        "description": "a card",
    }
    body.update(over)
    unsigned = {k: v for k, v in MarketCreateRequest(**body).model_dump().items() if k != "signature"}
    body["signature"] = _sign(seller_key, {"action": "market_create", **unsigned})
    return body


class TestValidateAmountFinite:
    @pytest.mark.parametrize(
        "bad", [math.inf, -math.inf, math.nan, "inf", "-Infinity", "nan", 1e20, "1e20", Decimal("Infinity")]
    )
    def test_non_finite_and_over_cap_rejected(self, bad):
        assert not SecurityValidator.validate_amount(bad)

    @pytest.mark.parametrize("good", [0, 1, 100.5, "0.5", Decimal("42"), 1e14])
    def test_finite_in_range_still_valid(self, good):
        assert SecurityValidator.validate_amount(good)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_price", [math.inf, -math.inf, math.nan])
async def test_market_create_rejects_non_finite_price(bad_price):
    """A signed create carrying inf/nan must hit the node's explicit
    finite check — 400 with the 'finite' detail, nothing stored."""
    seller = keys.PrivateKey(b"\x01" * 32)
    body = _create_body(seller, price=bad_price)
    with pytest.raises(HTTPException) as exc:
        await market_create(MarketCreateRequest(**body), _req())
    assert exc.value.status_code == 400
    assert "finite" in exc.value.detail
    assert market_mod._market_listings == []


@pytest.mark.asyncio
async def test_market_create_rejects_over_cap_finite_price():
    """A finite but absurd price is bounded by the node-side magnitude
    cap (SecurityValidator.MAX_AMOUNT via validate_amount) — 400, nothing
    stored."""
    seller = keys.PrivateKey(b"\x01" * 32)
    body = _create_body(seller, price=1e20)
    with pytest.raises(HTTPException) as exc:
        await market_create(MarketCreateRequest(**body), _req())
    assert exc.value.status_code == 400
    assert market_mod._market_listings == []


@pytest.mark.asyncio
async def test_listings_still_serialise_after_refused_inf_create():
    """End-to-end shape of the audit: attempt the poison write, then prove
    the listings payload still round-trips through JSON."""
    seller = keys.PrivateKey(b"\x01" * 32)
    with pytest.raises(HTTPException):
        await market_create(MarketCreateRequest(**_create_body(seller, price=math.inf)), _req())
    # a legitimate listing alongside proves the endpoint is healthy
    await market_create(MarketCreateRequest(**_create_body(seller)), _req())
    result = market_listings(_req())
    # strict mode: a stored inf/nan price would raise here — plain
    # json.dumps silently emits the invalid `Infinity` literal instead
    json.dumps(result, allow_nan=False)
    assert result["total"] == 1
