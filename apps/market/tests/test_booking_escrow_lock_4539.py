"""#4539 pins: the booking escrow leg.

Before the fix the fire-and-forget escrow create carried only
``{job_id, buyer, provider, amount}`` — no lock material — so the chain
create could only fail with "escrow lock is required" on every booking,
while the response falsely claimed ``escrow_contract_id: pending``. Now:

- a booking carrying buyer-signed lock material forwards exactly the lock
  keys to the chain escrow create;
- a booking without lock material reports ``awaiting_buyer_lock`` instead
  of the false pending claim.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.config import settings
from market_service.domain.market import MarketOffer
from market_service.routers import offers as offers_router
from market_service.storage import get_session_context

pytestmark = pytest.mark.asyncio

USER_KEY = "user-tier-key"
OP_KEY = "operator-tier-key"
BUYER = "0x39f4F9e3b08d72F38523adf0a630b00A3B3d4C9D"


def _uid() -> str:
    return uuid4().hex[:8]


@pytest.fixture
def tiered_keys(monkeypatch: pytest.MonkeyPatch):
    from market_service import main as market_main

    monkeypatch.setattr(market_main._market_user_key_auth, "expected_key", USER_KEY)
    monkeypatch.setattr(market_main._market_operator_key_auth, "expected_key", OP_KEY)
    monkeypatch.setattr(settings, "api_key", USER_KEY)
    monkeypatch.setattr(settings, "operator_api_key", OP_KEY)
    market_main._market_user_key_auth.auth_enabled = True
    market_main._market_operator_key_auth.auth_enabled = True


async def _seed_offer() -> str:
    async with get_session_context() as session:
        offer_id = f"offer4539_{_uid()}"
        session.add(
            MarketOffer(
                id=offer_id,
                provider="0x4901B2D95C0dDCbA0A761F95d35dC452844cC296",
                capacity=1,
                price=Decimal("0.05"),
                price_per_hour=Decimal("0.05"),
                status="available",
                chain_id="ait-testchain",
            )
        )
        await session.commit()
        return offer_id


def _book(client, offer_id: str, body: dict):
    return client.post(f"/v1/market/offers/{offer_id}/book", json=body, headers={"X-Api-Key": OP_KEY})


# --- extraction -----------------------------------------------------------


def test_lock_material_extracts_only_lock_keys():
    body = {
        "wallet": BUYER,
        "lock_tx": {"type": "ESCROW_LOCK"},
        "lock_signature": "sig",
        "lock_nonce": 7,
        "lock_fee": 360000,
        "duration_hours": 2,
        "unrelated": "junk",
    }
    material = offers_router.escrow_lock_material(body)
    assert material == {"lock_tx": {"type": "ESCROW_LOCK"}, "lock_signature": "sig", "lock_nonce": 7, "lock_fee": 360000}
    assert offers_router.escrow_lock_material({"wallet": BUYER}) == {}
    assert offers_router.escrow_lock_material({"lock_tx": None}) == {}


# --- forwarding ------------------------------------------------------------


async def test_create_escrow_bg_forwards_lock_material(monkeypatch):
    posts = []

    class _Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            posts.append({"url": url, "json": json, "headers": headers})
            resp = Mock()
            resp.status_code = 200
            resp.json.return_value = {"contract_id": "c1"}
            return resp

    monkeypatch.setattr(offers_router.httpx, "AsyncClient", _Client)
    lock = {"lock_tx": {"type": "ESCROW_LOCK", "amount": 1}, "lock_nonce": 3}
    await offers_router._create_escrow_bg("bid-1", BUYER, "0xProv", Decimal("0.05"), lock)
    assert len(posts) == 1
    payload = posts[0]["json"]
    assert payload["job_id"] == "bid-1"
    assert payload["lock_tx"] == {"type": "ESCROW_LOCK", "amount": 1}
    assert payload["lock_nonce"] == 3


# --- response semantics at the route --------------------------------------


async def test_booking_without_lock_material_reports_awaiting_buyer_lock(tiered_keys):
    from fastapi.testclient import TestClient

    from market_service.main import app

    offer_id = await _seed_offer()
    with TestClient(app) as client:
        r = _book(client, offer_id, {"wallet": BUYER, "duration_hours": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["escrow_status"] == "awaiting_buyer_lock"
    # the service row carries None — crucially NOT the false "(pending …)" claim
    assert body.get("escrow_contract_id") is None


async def test_booking_with_lock_material_reports_pending(tiered_keys, monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    # keep the background task from reaching any real chain node
    monkeypatch.setattr(offers_router, "_create_escrow_bg", AsyncMock())

    offer_id = await _seed_offer()
    with TestClient(app) as client:
        r = _book(
            client,
            offer_id,
            {"wallet": BUYER, "duration_hours": 1, "lock_tx": {"type": "ESCROW_LOCK"}, "lock_nonce": 1},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["escrow_status"] == "lock_submitted"
    assert body["escrow_contract_id"] == "(pending — created in background)"
    # the forwarder received the extracted material
    args = offers_router._create_escrow_bg.await_args
    assert args.args[4] == {"lock_tx": {"type": "ESCROW_LOCK"}, "lock_nonce": 1}
