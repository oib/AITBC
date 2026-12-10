"""#4539 pins: the booking escrow leg.

Before the fix the fire-and-forget escrow create carried only
``{job_id, buyer, provider, amount}`` — no lock material — so the chain
create could only fail with "escrow lock is required" on every booking,
while the response falsely claimed ``escrow_contract_id: pending``. Now:

- lock material is classified at the boundary BEFORE the booking consumes
  the offer: partial material (signature without nonce, nonce/fee-only, a
  non-ESCROW_LOCK lock_tx) is a guaranteed-dead chain input and rejected
  with a 400 while the offer stays available;
- a pre-built lock_tx is complete only as a FULLY SIGNED envelope
  (signature/sig + chain_id/from/to/amount/fee/nonce/payload) — an unsigned
  ``{"type": "ESCROW_LOCK"}`` stub is incomplete like any other partial shape;
- complete lock material is created synchronously after the commit and the
  response states the actual outcome — ``created`` with the contract id, or
  ``lock_failed`` with the chain error — never a false pending claim;
- a booking without lock material reports ``awaiting_buyer_lock``.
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


def _signed_envelope(**overrides):
    env = {
        "type": "ESCROW_LOCK",
        "chain_id": "ait-testchain",
        "from": BUYER,
        "to": "0x4901B2D95C0dDCbA0A761F95d35dC452844cC296",
        "amount": 100,
        "fee": 1,
        "nonce": 7,
        "payload": {"action": "escrow_lock", "job_id": "j1"},
        "signature": "0xdeadbeef",
    }
    env.update(overrides)
    return env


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


async def test_create_escrow_forwards_lock_material(monkeypatch):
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
    ok, detail = await offers_router._create_escrow("bid-1", BUYER, "0xProv", Decimal("0.05"), lock)
    assert ok is True
    assert detail == "c1"
    assert len(posts) == 1
    payload = posts[0]["json"]
    assert payload["job_id"] == "bid-1"
    assert payload["lock_tx"] == {"type": "ESCROW_LOCK", "amount": 1}
    assert payload["lock_nonce"] == 3


async def test_create_escrow_reports_chain_failure(monkeypatch):
    """A chain rejection reaches the caller as (False, error) — the honest
    failure the fire-and-forget shape swallowed into the journal."""

    class _Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            resp = Mock()
            resp.status_code = 400
            resp.text = "lock_tx type must be ESCROW_LOCK"
            return resp

    monkeypatch.setattr(offers_router.httpx, "AsyncClient", _Client)
    ok, detail = await offers_router._create_escrow("bid-1", BUYER, "0xProv", Decimal("0.05"), {"lock_nonce": 1})
    assert ok is False
    assert "400" in detail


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


async def test_booking_with_complete_lock_material_reports_created(tiered_keys, monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    monkeypatch.setattr(offers_router, "_create_escrow", AsyncMock(return_value=(True, "c1")))

    offer_id = await _seed_offer()
    with TestClient(app) as client:
        r = _book(
            client,
            offer_id,
            {"wallet": BUYER, "duration_hours": 1, "lock_tx": _signed_envelope(), "lock_nonce": 1},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["escrow_status"] == "created"
    assert body["escrow_contract_id"] == "c1"
    # the forwarder received the extracted material
    args = offers_router._create_escrow.await_args
    assert args.args[4] == {"lock_tx": _signed_envelope(), "lock_nonce": 1}


async def test_booking_reports_lock_failed_when_chain_rejects(tiered_keys, monkeypatch):
    from fastapi.testclient import TestClient

    from market_service.main import app

    monkeypatch.setattr(
        offers_router, "_create_escrow", AsyncMock(return_value=(False, "chain escrow create returned 400: bad lock"))
    )

    offer_id = await _seed_offer()
    with TestClient(app) as client:
        r = _book(
            client,
            offer_id,
            {"wallet": BUYER, "duration_hours": 1, "lock_tx": _signed_envelope(), "lock_nonce": 1},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    # the booking itself committed — but the escrow state is honest: failed,
    # with the chain's error surfaced, and no contract-id claim at all
    assert body["escrow_status"] == "lock_failed"
    assert "400" in body["escrow_error"]
    assert body.get("escrow_contract_id") is None


# --- boundary classification (#4539 respin) -------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"lock_signature": "sig"},  # signature without the nonce the chain cannot reconstruct
        {"lock_nonce": 1},  # nonce alone signs nothing
        {"lock_fee": 360000},  # fee alone signs nothing
        {"lock_nonce": 1, "lock_fee": 360000},  # nonce+fee without signature
        {"lock_tx": {"type": "WRONG_TYPE"}},  # guaranteed chain rejection
        {"lock_tx": "not-an-object"},
        {"lock_tx": {"type": "ESCROW_LOCK"}},  # unsigned stub — guaranteed dead at admission
        {"lock_signature": "sig", "lock_nonce": "not-an-int"},
    ]
    + [
        # each missing canonical envelope key is guaranteed dead at admission
        {"lock_tx": _signed_envelope(**{k: None})}
        for k in ("from", "to", "amount", "fee", "nonce", "chain_id", "payload", "signature")
    ]
    + [
        {"lock_tx": _signed_envelope(signature="", sig="")},  # empty signature counts as unsigned
        {"lock_tx": _signed_envelope(payload="not-a-dict")},
    ],
)
async def test_incomplete_lock_material_rejected_before_booking(tiered_keys, extra):
    from fastapi.testclient import TestClient

    from market_service.main import app

    offer_id = await _seed_offer()
    with TestClient(app) as client:
        r = _book(client, offer_id, {"wallet": BUYER, "duration_hours": 1, **extra})
        assert r.status_code == 400, (extra, r.text)
        assert "incomplete escrow lock material" in r.json()["error"]
        # decisive: the offer was NOT consumed — the caller can correct and retry
        check = client.get(f"/v1/market/offers/{offer_id}", headers={"X-Api-Key": OP_KEY})
        assert check.status_code == 200
        assert check.json()["status"] == "available"


def test_lock_material_state_classification():
    assert offers_router.lock_material_state({"wallet": BUYER})[1] == "absent"
    assert offers_router.lock_material_state({"lock_tx": _signed_envelope()})[1] == "complete"
    # the legacy sig alias the chain normalizes counts as signed
    env = _signed_envelope()
    env["sig"] = env.pop("signature")
    assert offers_router.lock_material_state({"lock_tx": env})[1] == "complete"
    assert offers_router.lock_material_state({"lock_signature": "sig", "lock_nonce": 7})[1] == "complete"
    assert offers_router.lock_material_state({"lock_signature": "sig", "lock_nonce": "7", "lock_fee": 5})[1] == "complete"
    assert offers_router.lock_material_state({"lock_signature": "sig"})[1] == "incomplete"
    assert offers_router.lock_material_state({"lock_nonce": 1})[1] == "incomplete"
    assert offers_router.lock_material_state({"lock_signature": "sig", "lock_nonce": "x"})[1] == "incomplete"
    # the Validator's bounce case: unsigned/partial envelopes are incomplete
    assert offers_router.lock_material_state({"lock_tx": {"type": "ESCROW_LOCK"}})[1] == "incomplete"
    assert offers_router.lock_material_state({"lock_tx": _signed_envelope(signature=None, sig=None)})[1] == "incomplete"
    assert offers_router.lock_material_state({"lock_tx": _signed_envelope(nonce=None)})[1] == "incomplete"
