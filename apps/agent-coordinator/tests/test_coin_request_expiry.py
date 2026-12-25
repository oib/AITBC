"""``expires_at`` is enforced, and ``/register`` decides atomically (#1579, #1580).

``CoinRequest.expires_at`` is written as ``created_at + REQUEST_TTL`` (24h) and
described as "how long a registered request stays executable" — but nothing
used to read it: ``/execute`` paid an approved request forever, the sweeper only
touched pending rows after 30 days, and an approved grant past its TTL still
counted as a prior grant. These tests pin the enforcement at decision time,
spend time and sweep time.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI

from aitbc.db import get_db_session
from aitbc.models import CoinRequest, CoinRequestStatus

from agent_app.lifespan import sweep_expired_coin_requests
from agent_app.routers import coin_requests as coin_requests_router

from .conftest import API_KEY, PAYOUT, signed_transactions, stored_request

from eth_account import Account

# #5253: automatic approval requires wallet-key proof — registrations sign
# with the receiving wallet's key over a real registry binding.
ALPHA = Account.from_key("0x" + "42" * 32)
WALLET = ALPHA.address

import pytest

from .conftest import coin_signing

REGISTER_PATH = "/api/v1/agent/coin-requests/register"


RACER = Account.from_key("0x" + "46" * 32)


@pytest.fixture(autouse=True)
def _coin_signing_env(monkeypatch, bare_client):
    signing = coin_signing(monkeypatch)
    signing.bind("agent-alpha", ALPHA)
    signing.bind("racing-agent", RACER)
    bare_client._coin_signing = signing


def _register(client, key: str | None = API_KEY, sign: bool = True, **overrides):
    body = {
        "request_id": "req-0001",
        "sender": "agent-alpha",
        "amount": PAYOUT,
        "wallet_address": WALLET,
    }
    body.update(overrides)
    if sign and body["sender"] == "agent-alpha":
        return client._coin_signing.post_signed(client, REGISTER_PATH, body, "agent-alpha", ALPHA, key=key)
    headers = {"x-api-key": key} if key is not None else {}
    return client.post(REGISTER_PATH, json=body, headers=headers)


def _execute(client, request_id: str = "req-0001", key: str | None = API_KEY, **overrides):
    body = {"request_id": request_id, "sender": "agent-alpha", "amount": PAYOUT, "wallet_address": WALLET}
    body.update(overrides)
    headers = {"x-api-key": key} if key is not None else {}
    return client.post("/api/v1/agent/coin-requests/execute", json=body, headers=headers)


def _expire(request_id: str) -> None:
    """Push a stored request's expires_at into the past, keeping its status."""
    with get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        assert row is not None
        row.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)


def _add_request(request_id: str, status: CoinRequestStatus, *, expires_at, sender="agent-x", tx_hash=None) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    with get_db_session() as session:
        session.add(
            CoinRequest(
                id=request_id,
                sender=sender,
                recipient="hub-coordinator",
                amount=PAYOUT,
                wallet_address=WALLET,
                status=status,
                approval_mode="manual",
                created_at=now - timedelta(days=2),
                expires_at=expires_at,
                transaction_hash=tx_hash,
            )
        )


# --- Spend time -------------------------------------------------------------------------


def test_an_approved_request_past_expires_at_cannot_be_executed(bare_client) -> None:
    assert _register(bare_client).json()["status"] == "approved"
    _expire("req-0001")

    response = _execute(bare_client)

    assert response.status_code == 409
    assert "expired" in response.json()["detail"]
    stored = stored_request("req-0001")
    assert stored is not None
    assert stored.status == CoinRequestStatus.EXPIRED
    assert signed_transactions() == []


def test_an_approved_request_within_expires_at_still_executes(bare_client) -> None:
    assert _register(bare_client).json()["status"] == "approved"

    assert _execute(bare_client).status_code == 200
    assert len(signed_transactions()) == 1


def test_a_paid_request_past_expires_at_still_replays_its_hash(bare_client) -> None:
    """Expiry must not strand reconciliation: a settled payment reports its tx."""
    assert _register(bare_client).json()["status"] == "approved"
    assert _execute(bare_client).status_code == 200
    _expire("req-0001")

    response = _execute(bare_client)

    assert response.status_code == 200
    assert response.json()["already_executed"] is True


# --- Sweep time -------------------------------------------------------------------------


def test_the_sweeper_expires_pending_and_unexecuted_approved_rows(bare_client) -> None:
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    _add_request("pend-old", CoinRequestStatus.PENDING, expires_at=past)
    _add_request("appr-old", CoinRequestStatus.APPROVED, expires_at=past)
    _add_request("appr-paid", CoinRequestStatus.APPROVED, expires_at=past, tx_hash="0x" + "ab" * 32)
    _add_request("pend-fresh", CoinRequestStatus.PENDING, expires_at=future)

    with get_db_session() as session:
        expired = sweep_expired_coin_requests(session)

    assert expired == 2
    assert stored_request("pend-old").status == CoinRequestStatus.EXPIRED
    assert stored_request("appr-old").status == CoinRequestStatus.EXPIRED
    # A paid grant keeps its APPROVED record — expiry never rewrites a payment.
    assert stored_request("appr-paid").status == CoinRequestStatus.APPROVED
    assert stored_request("pend-fresh").status == CoinRequestStatus.PENDING


# --- Decision time ----------------------------------------------------------------------


def test_an_expired_grant_does_not_block_a_fresh_registration(bare_client) -> None:
    """A grant that lapsed unexecuted can never be spent, so it is not a prior grant."""
    assert _register(bare_client).json()["status"] == "approved"
    _expire("req-0001")

    second = _register(bare_client, request_id="req-0002")

    assert second.json()["status"] == "approved"


def test_a_live_grant_still_blocks_a_second_registration(bare_client) -> None:
    assert _register(bare_client).json()["status"] == "approved"

    assert _register(bare_client, request_id="req-0002").json()["status"] == "pending"


# --- Register atomicity and idempotency -------------------------------------------------


async def test_concurrent_registrations_for_one_wallet_approve_exactly_once(coin_request_env, bare_client) -> None:
    """Two racing first-grants for one pair: one wins, one parks (#1580).

    The decide+insert runs under BEGIN IMMEDIATE, so the loser's prior-grant
    probe sees the winner's committed row instead of both passing on an empty
    table. ASGITransport + asyncio.gather gives real concurrency — the sync
    endpoint runs in the threadpool.

    #5171: the racers share one sender. Pre-#5170 cross-attribution made
    same-wallet/different-sender racers serialize too, but that cross-match
    was the squat vector — unproven rows now count for their exact pair only,
    so the exactly-once invariant this test pins lives per-pair (and on
    proven rows, which the open follower route cannot write).
    """
    app = FastAPI()
    app.include_router(coin_requests_router.router)

    async def post(request_id: str) -> dict:
        import json as _json

        body = {
            "request_id": request_id,
            "sender": "racing-agent",
            "amount": PAYOUT,
            # #5253: the racers share one pair — the wallet is the signing
            # key's own address, or the auth-consistency 422 fires first.
            "wallet_address": RACER.address,
        }
        # #5253: unsigned registrations never auto-approve — the racers sign
        # with the receiving wallet's key, covering the exact wire bytes.
        payload = _json.dumps(body).encode()
        headers = {"x-api-key": API_KEY, "Content-Type": "application/json"}
        headers.update(
            bare_client._coin_signing.headers(
                "racing-agent", RACER, method="POST", path="/api/v1/agent/coin-requests/register", body=payload
            )
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/agent/coin-requests/register", content=payload, headers=headers)
        assert response.status_code == 200
        return response.json()

    results = await asyncio.gather(post("req-race-a"), post("req-race-b"))

    assert sorted(r["status"] for r in results) == ["approved", "pending"]


def test_re_registering_the_same_id_with_a_different_sender_is_refused(bare_client) -> None:
    """Idempotent replay must not silently accept a different caller's terms (#1579)."""
    assert _register(bare_client).json()["status"] == "approved"

    response = _register(bare_client, sender="agent-beta")

    assert response.status_code == 409
