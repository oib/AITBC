"""#5191 pins — a hosted rental's refund protection lasts the hire, not the
capped 15-minute mirror expiry.

The submit cap clamps every job's ttl to ``job_ttl_seconds`` (900 s), so
``POST /v1/jobs`` stores ``expires_at = booking + 15 min`` whatever the CLI
asks for the hire. Pre-fix the escrow refund relay treated the hire as over
once that mirror expiry passed — the buyer clawed the escrow back mid-hire
while the provider went on hosting.

Post-fix the relay consults the market service — the authoritative settlement
clock the rental sweeper itself settles on — and protects the escrow for the
market-recorded hire end plus the settle margin. The protection and the
settlement key off the same clock, so they cannot diverge by construction.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.escrow_refund_relay import EscrowRefundRelayService

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0xF4924759508E420eeD947BD33326731B11c4B7Df"
MKT_JOB = "sw_job_ipfs_test5191"

HIRE_LIVE = (datetime.now(UTC) + timedelta(days=20)).isoformat()
HIRE_ENDED = (datetime.now(UTC) - timedelta(days=2)).isoformat()


def _escrow(job_id: str) -> dict:
    return {
        "job_id": job_id,
        "contract_id": "0xc1",
        "state": "funded",
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": "2.0",
        "released_at": None,
        "refunded_at": None,
        "release_tx_hash": None,
        "refund_tx_hash": None,
        "lock_tx_hash": "0xlocktx",
    }


def _wire(client: AsyncMock, escrow: dict, market_answer, lock_payload: dict | None = None):
    """Route the relay's chain+market reads: escrow fetch, lock-tx fetch,
    market rental lookup."""
    payload = lock_payload if lock_payload is not None else {"market_job_id": MKT_JOB, "job_id": escrow["job_id"]}

    def _get(url, *a, **kw):
        if "/v1/market/jobs/" in url:
            if isinstance(market_answer, Exception):
                raise market_answer
            return market_answer
        if "/rpc/transaction/" in url:
            return {"tx_hash": "0xlocktx", "type": "ESCROW_LOCK", "payload": payload, "block_height": 10}
        return escrow

    client.get.side_effect = _get
    client.get_json.return_value = []
    client.post = AsyncMock(return_value={"success": True, "refund_tx_hash": "0xref1"})
    return client


def _relay(db_session) -> EscrowRefundRelayService:
    return EscrowRefundRelayService(db_session)


def _plant_job(db_session, job_id: str, state: str, *, expires_at: datetime) -> None:
    db_session.add(
        Job(
            id=job_id,
            client_id="client-5191",
            state=state,
            payload={"type": "ipfs", "source": "market_host", "market_job_id": MKT_JOB},
            expires_at=expires_at,
        )
    )
    db_session.commit()


def _refund_raises(db_session, job_id: str, client: AsyncMock):
    """Run the enforce gate directly; return the raised HTTPException or None."""
    svc = _relay(db_session)
    escrow = _escrow(job_id)
    import asyncio

    try:
        asyncio.run(svc._enforce_job_refundable(client, "client-5191", False, job_id, escrow))
    except HTTPException as exc:
        return exc
    return None


# ---------------------------------------------------------------------------
# Attack pins — the audit's exact repro rows. The mirror expiry has passed
# (the capped 15-minute shape) but the market-recorded hire is live.
# ---------------------------------------------------------------------------


def test_attack_cancelled_mirror_past_capped_expiry_refused_while_hire_live(db_session):
    """Audit row 4: buyer cancels first, 16 minutes in — pre-fix the terminal
    row plus the passed mirror expiry relayed the refund. The market clock
    says the hire runs 20 more days — 409, no chain post."""
    job_id = "job-5191-attack1"
    _plant_job(db_session, job_id, "CANCELED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    client = _wire(AsyncMock(), _escrow(job_id), {"job_id": MKT_JOB, "expires_at": HIRE_LIVE, "state": "in_use"})
    exc = _refund_raises(db_session, job_id, client)
    assert exc is not None and exc.status_code == 409, f"mid-hire refund of a cancelled rental relayed: {exc}"
    client.post.assert_not_called()


def test_attack_queued_mirror_past_capped_expiry_refused_while_hire_live(db_session):
    """Audit row 3: job still open, 16 minutes in — pre-fix the passed mirror
    expiry opened the refund even without a cancel. 409, no chain post."""
    job_id = "job-5191-attack2"
    _plant_job(db_session, job_id, "QUEUED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    client = _wire(AsyncMock(), _escrow(job_id), {"job_id": MKT_JOB, "expires_at": HIRE_LIVE, "state": "in_use"})
    exc = _refund_raises(db_session, job_id, client)
    assert exc is not None and exc.status_code == 409, f"mid-hire refund of a live rental relayed: {exc}"
    client.post.assert_not_called()


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


def test_control_refund_opens_after_hire_end_plus_margin(db_session):
    """The custody-safe valve: the market-recorded hire ended two days ago —
    past the settle margin — so the refund proceeds as designed."""
    job_id = "job-5191-ended"
    _plant_job(db_session, job_id, "CANCELED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    client = _wire(AsyncMock(), _escrow(job_id), {"job_id": MKT_JOB, "expires_at": HIRE_ENDED, "state": "completed"})
    exc = _refund_raises(db_session, job_id, client)
    assert exc is None, f"the post-hire custody-safe refund must stay open: {exc and exc.detail}"


def test_control_market_unreachable_fails_closed(db_session):
    """A market lookup that cannot answer must never open the refund — the
    relay doctrine: a failed lookup is a refusal, not a pass."""
    job_id = "job-5191-marketdown"
    _plant_job(db_session, job_id, "CANCELED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    client = _wire(AsyncMock(), _escrow(job_id), ConnectionError("market unreachable"))
    exc = _refund_raises(db_session, job_id, client)
    assert exc is not None and exc.status_code == 502, f"market-down must fail closed retryable: {exc}"
    client.post.assert_not_called()


def test_control_unknown_rental_falls_back_to_ordinary_rules(db_session):
    """A binding that names no real market job never funded a rental — no
    victim exists, so the ordinary terminal-row rules apply (refundable)."""
    import httpx

    job_id = "job-5191-notrental"
    _plant_job(db_session, job_id, "CANCELED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    resp = httpx.Response(404, json={"error": "not found"}, request=httpx.Request("GET", "http://x"))
    err = httpx.HTTPStatusError("404", request=resp.request, response=resp)
    client = _wire(AsyncMock(), _escrow(job_id), err)
    exc = _refund_raises(db_session, job_id, client)
    assert exc is None, f"a binding to a nonexistent rental must not trap the ordinary refund: {exc and exc.detail}"


def test_control_market_record_without_expiry_fails_closed(db_session):
    """A market record that cannot prove the hire end fails closed — never
    guess at a money-path window."""
    job_id = "job-5191-noexpiry"
    _plant_job(db_session, job_id, "CANCELED", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    client = _wire(AsyncMock(), _escrow(job_id), {"job_id": MKT_JOB, "expires_at": None, "state": "in_use"})
    exc = _refund_raises(db_session, job_id, client)
    assert exc is not None and exc.status_code == 409, f"unprovable hire end must fail closed: {exc}"
    client.post.assert_not_called()


def test_control_within_capped_window_still_refused_without_consultation_gap(db_session):
    """The first 15 minutes stay protected exactly as pre-fix even if the
    market says nothing new — the mirror window is never weakened."""
    job_id = "job-5191-first15"
    _plant_job(db_session, job_id, "QUEUED", expires_at=datetime.now(UTC) + timedelta(minutes=10))
    client = _wire(AsyncMock(), _escrow(job_id), {"job_id": MKT_JOB, "expires_at": HIRE_ENDED, "state": "completed"})
    exc = _refund_raises(db_session, job_id, client)
    assert exc is not None and exc.status_code == 409, f"the live mirror window must still refuse: {exc}"
    client.post.assert_not_called()


# ---------------------------------------------------------------------------
# The audit's test-shape requirement: book through the real POST /v1/jobs
# without hand-setting expires_at — the capped expiry is whatever production
# produces, and the mid-hire refund must still refuse.
# ---------------------------------------------------------------------------


def test_booked_through_post_jobs_mid_hire_refund_refused(client, db_session):
    """End-to-end pin: the CLI's real request body (ttl = hire + 1 day for a
    30-day hire) goes through the real submit path — the cap stores 900 s.
    Sixteen minutes later (the row aged, the production relationship
    preserved) the buyer's relay refund must refuse 409 on the market clock,
    exactly the audit's repro row."""
    from sqlmodel import select as _select

    from aitbc.auth import create_access_token
    from coordinator_api.contexts.infrastructure.domain.user import User, Wallet

    sub = "c-relaybooking"
    if db_session.get(User, sub) is None:
        db_session.add(User(id=sub, email=f"{sub}@example.com", username=sub))
    existing = db_session.execute(_select(Wallet).where(Wallet.address == BUYER.lower())).scalars().first()
    if existing is not None:
        existing.user_id = sub
    else:
        db_session.add(Wallet(user_id=sub, address=BUYER.lower()))
    db_session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(sub, 'client')}"}

    days = 30
    job_data = {
        "payload": {
            "type": "ipfs",
            "model": "",
            "source": "market_host",
            "market_job_id": MKT_JOB,
            "offer_id": "offer-1",
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "actual_cost_ait": "2.0",
        },
        "constraints": {},
        "ttl_seconds": days * 86400 + 86400,
        "payment_amount": "2.0",
        "payment_currency": "AITBC",
        "buyer_address": BUYER,
        "provider_address": PROVIDER,
    }
    created = client.post("/v1/jobs", json=job_data, headers=headers)
    assert created.status_code in (200, 201), f"booking failed: {created.status_code} {created.text[:200]}"
    job_id = created.json()["job_id"]

    # The cap did its work — the stored expiry is 15 minutes, not the hire.
    row = db_session.get(Job, job_id)
    assert row is not None
    ttl_used = (row.expires_at.replace(tzinfo=UTC) - row.requested_at.replace(tzinfo=UTC)).total_seconds()
    assert ttl_used <= 900, f"the cap must clamp the hire-length ttl: {ttl_used}"

    # Age the row sixteen minutes — expires_at/requested_at shift together,
    # preserving the production-produced relationship. No hand-set expiry.
    age = timedelta(minutes=16)
    row.requested_at = row.requested_at - age
    row.expires_at = row.expires_at - age
    db_session.add(row)
    db_session.commit()

    escrow = _escrow(job_id)
    with patch("coordinator_api.contexts.payments.services.escrow_refund_relay.AsyncAITBCHTTPClient") as mock_cls:
        mock_client = _wire(
            AsyncMock(),
            escrow,
            {"job_id": MKT_JOB, "expires_at": HIRE_LIVE, "state": "in_use"},
        )
        mock_cls.return_value = mock_client
        response = client.post("/v1/escrow/refund", json={"job_id": job_id}, headers=headers)
    assert response.status_code == 409, (
        f"mid-hire refund relayed for a real capped booking: {response.status_code} {response.text[:200]}"
    )
    mock_client.post.assert_not_called()
