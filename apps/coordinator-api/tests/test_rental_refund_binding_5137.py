"""#5137 pins — a buyer must not refund a live market rental through any
coordinator path, whatever the mirror rows say.

The #5077 gate keyed on the informal ``payload.source == "market_host"``
mirror text — client-shaped, and simply omitted in the attack. The
recognition that cannot be left out is the ``market_job_id`` binding: the
funding validation forces it onto the job payload and the payment meta of
every coordinator-funded rental row, and the chain-signed ESCROW_LOCK
carries it immutably for every real rental.

Three money paths are pinned:
1. the direct payments refund — market_job_id in the job payload OR the
   payment meta refuses exactly as the source marker does;
2. the stuck-escrow sweeper — a rental row is never a refund candidate,
   even cancelled;
3. the escrow refund relay — a market-bound escrow inside its hire window
   refuses whatever the mirror job's state, while the custody-safe
   post-expiry refund stays open.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session, select

from aitbc.auth import create_access_token
from aitbc_shared import JobPayment, PaymentEscrow
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.domain.user import User, Wallet
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

CLIENT = "client-1"
BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0xF4924759508E420eeD947BD33326731B11c4B7Df"
RELAY_PATCH = "coordinator_api.contexts.payments.services.escrow_refund_relay.AsyncAITBCHTTPClient"


def _plant(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    payload: dict | None = None,
    meta: dict | None = None,
    payment_status: str = "escrowed",
    state: str = "QUEUED",
) -> None:
    job = Job(
        id=job_id,
        client_id=CLIENT,
        state=state,
        payload=payload or {},
        payment_id=payment_id,
        payment_status=payment_status,
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=CLIENT,
        amount=5,
        currency="AITBC",
        status=payment_status,
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=datetime.now(UTC),
        meta_data=meta or {},
    )
    escrow = PaymentEscrow(
        payment_id=payment_id,
        amount=5,
        currency="AITBC",
        address="escrow_address_for_payment",
        is_active=True,
        is_released=False,
        is_refunded=False,
    )
    session.add(job)
    session.add(payment)
    session.add(escrow)
    session.commit()


def _locked_chain_mock(mock_client_cls) -> AsyncMock:
    mock_client = AsyncMock()
    mock_client.get.return_value = {"state": "locked"}
    mock_client.get_json.return_value = []
    mock_client.post.return_value = {"success": True, "refund_tx_hash": "0xrefund"}
    mock_client_cls.return_value = mock_client
    return mock_client


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


# ---------------------------------------------------------------------------
# 1. the direct payments refund — binding recognition without the marker
# ---------------------------------------------------------------------------


@patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
def test_direct_refund_refused_without_source_marker_when_payload_binds(mock_client_cls, payment_session):
    """Attack pin (the audit's exact omission): payload carries the
    market_job_id binding but no source marker — the rental is real, the
    informal marker is gone. Pre-fix the rail gate never fires and the
    refund executes."""
    _plant(
        payment_session,
        "job-nomarker",
        "pay-nomarker",
        payload={"type": "ipfs", "market_job_id": "mktjob_1"},
    )
    mock_client = _locked_chain_mock(mock_client_cls)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(PaymentService(payment_session).refund_payment(CLIENT, "job-nomarker", "pay-nomarker", "buyer_requested"))

    assert exc_info.value.status_code == 403
    mock_client.post.assert_not_called()
    assert payment_session.get(JobPayment, "pay-nomarker").status == "escrowed"


@patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
def test_direct_refund_refused_when_only_payment_meta_binds(mock_client_cls, payment_session):
    """Attack pin: neither source nor payload binding — only the payment
    meta carries market_job_id (the other unomittable funding-validated
    shape). The refund must still refuse."""
    _plant(
        payment_session,
        "job-metaonly",
        "pay-metaonly",
        payload={"type": "ipfs"},
        meta={"market_job_id": "mktjob_1"},
    )
    mock_client = _locked_chain_mock(mock_client_cls)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(PaymentService(payment_session).refund_payment(CLIENT, "job-metaonly", "pay-metaonly", "buyer_requested"))

    assert exc_info.value.status_code == 403
    mock_client.post.assert_not_called()


@patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient")
def test_direct_refund_plain_job_still_works(mock_client_cls, payment_session):
    """Control: a regular coordinator job with no binding and no delivery
    keeps the self-serve refund — the guard must not overreach."""
    _plant(payment_session, "job-plain", "pay-plain", payload={"type": "inference"})
    _locked_chain_mock(mock_client_cls)

    result = asyncio.run(PaymentService(payment_session).refund_payment(CLIENT, "job-plain", "pay-plain", "buyer_requested"))

    assert result is not False, f"the plain-job self-serve refund must survive: {result}"


# ---------------------------------------------------------------------------
# 2. the stuck-escrow sweeper — rentals are never candidates
# ---------------------------------------------------------------------------


def _sweeper_plant(sweep_session, job_id, payment_id, *, payload, state="CANCELED"):
    job = Job(
        id=job_id,
        client_id=CLIENT,
        state=state,
        payload=payload,
        constraints={},
        payment_id=payment_id,
        payment_status="escrowed",
        requested_at=datetime.now(UTC) - timedelta(seconds=600),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=CLIENT,
        amount=Decimal("0.001"),
        currency="AITBC",
        status="escrowed",
        payment_method="aitbc_token",
        escrow_address="escrow_abc",
        escrowed_at=datetime.now(UTC) - timedelta(seconds=400),
        updated_at=datetime.now(UTC) - timedelta(seconds=400),
        meta_data={},
    )
    sweep_session.add(job)
    sweep_session.add(payment)
    sweep_session.commit()
    return job, payment


@pytest.fixture
def sweep_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def test_sweeper_never_refunds_cancelled_rental(sweep_session):
    """Attack pin (the audit's exact path): the buyer cancels the mirror
    job — CANCELED plus an old escrowed payment is the sweeper's canonical
    candidate shape. The market_job_id binding must keep it out even so."""
    job, payment = _sweeper_plant(
        sweep_session,
        "job-sweeprental",
        "pay-sweeprental",
        payload={"type": "ipfs", "market_job_id": "mktjob_1"},
    )
    sweeper = StuckEscrowSweeper()
    should, reason = sweeper._is_stuck(job, payment)
    assert not should, f"a cancelled rental became a sweeper refund candidate: {reason}"


def test_sweeper_still_refunds_plain_cancelled_job(sweep_session):
    """Control: the plain cancel-then-sweep self-custody path survives —
    a non-rental job's held escrow is exactly what the sweeper exists for."""
    job, payment = _sweeper_plant(
        sweep_session,
        "job-sweepplain",
        "pay-sweepplain",
        payload={"type": "inference"},
    )
    sweeper = StuckEscrowSweeper()
    should, reason = sweeper._is_stuck(job, payment)
    assert should, f"the plain-job sweeper refund must survive: {reason}"


# ---------------------------------------------------------------------------
# 3. the relay — the hire window rules whatever the mirror job says
# ---------------------------------------------------------------------------


def _relay_actor(db_session: Session, sub: str, buyer: str = BUYER) -> dict[str, str]:
    if db_session.get(User, sub) is None:
        db_session.add(User(id=sub, email=f"{sub}@example.com", username=sub))
    existing = db_session.execute(select(Wallet).where(Wallet.address == buyer.lower())).scalars().first()
    if existing is not None:
        existing.user_id = sub
    else:
        db_session.add(Wallet(user_id=sub, address=buyer.lower()))
    db_session.commit()
    return {"Authorization": f"Bearer {create_access_token(sub, 'client')}"}


def _relay_escrow(**extra) -> dict:
    escrow = {
        "job_id": "job-relayrental",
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
    escrow.update(extra)
    return escrow


def _relay_job(
    db_session: Session, job_id: str, state: str, *, expires_in_hours: float = 24, client_id: str = "client-relay"
) -> None:
    db_session.add(
        Job(
            id=job_id,
            client_id=client_id,
            state=state,
            payload={"type": "ipfs"},
            expires_at=datetime.now(UTC) + timedelta(hours=expires_in_hours),
        )
    )
    db_session.commit()


def _relay_client_mock(mock_cls, escrow, lock_payload, refund_answer, market_answer=None):
    """Wire the chain mock: escrow fetch, lock-tx fetch, refund post — plus the
    market rental lookup the relay consults for bound escrows (#5191). The
    default answers a live hire, the production-reachable shape for a rental
    in progress; the valve control passes an ended hire explicitly."""
    if market_answer is None:
        market_answer = {
            "job_id": "mktjob_1",
            "expires_at": (datetime.now(UTC) + timedelta(days=20)).isoformat(),
            "state": "in_use",
        }
    client = AsyncMock()

    def _get(url, *a, **kw):
        if "/v1/market/jobs/" in url:
            return market_answer
        if "/rpc/transaction/" in url:
            return {"tx_hash": "0xlocktx", "type": "ESCROW_LOCK", "payload": lock_payload, "block_height": 10}
        return escrow

    client.get.side_effect = _get
    client.get_json.return_value = []
    client.post = AsyncMock(return_value=refund_answer)
    mock_cls.return_value = client
    return client


def test_relay_refuses_market_bound_escrow_for_cancelled_job_within_window(client, db_session):
    """Attack pin (the audit's cancel-then-relay path): the mirror job is
    CANCELED — terminal-unpaid, refundable pre-fix — but the signed lock
    binds a market job and the hire window still runs. 409, no chain call."""
    _relay_job(db_session, "job-relayrental", "CANCELED", expires_in_hours=24, client_id="c-relayattack")
    headers = _relay_actor(db_session, "c-relayattack")
    escrow = _relay_escrow()

    with patch(RELAY_PATCH) as mock_cls:
        mock_client = _relay_client_mock(
            mock_cls,
            escrow,
            {"market_job_id": "mktjob_1", "job_id": "job-relayrental"},
            {"success": True, "refund_tx_hash": "0xref1"},
        )
        response = client.post("/v1/escrow/refund", json={"job_id": "job-relayrental"}, headers=headers)

    assert response.status_code == 409, f"cancelled rental relayed to a refund: {response.status_code} {response.text[:200]}"
    mock_client.post.assert_not_called()


def test_relay_refund_plain_cancelled_job_still_works(client, db_session):
    """Control: a normal job — no market binding in the lock — keeps the
    cancel-then-refund self-custody path. This is the designed flow the
    fix must not kill."""
    _relay_job(db_session, "job-relayplain", "CANCELED", expires_in_hours=24, client_id="c-relayplain")
    headers = _relay_actor(db_session, "c-relayplain")
    escrow = _relay_escrow(job_id="job-relayplain")

    with patch(RELAY_PATCH) as mock_cls:
        _relay_client_mock(
            mock_cls,
            escrow,
            {"job_id": "job-relayplain"},
            {"success": True, "refund_tx_hash": "0xref1", "contract_id": "0xc1"},
        )
        response = client.post("/v1/escrow/refund", json={"job_id": "job-relayplain"}, headers=headers)

    assert response.status_code == 200, (
        f"the plain cancel-then-refund path must survive: {response.status_code} {response.text[:200]}"
    )


def test_relay_market_bound_past_expiry_stays_refundable(client, db_session):
    """Control: the custody-safe valve — the hire window has passed, so even
    a market-bound escrow refunds through the relay as #3979 designed."""
    _relay_job(db_session, "job-relayexpired", "CANCELED", expires_in_hours=-1, client_id="c-relayexpired")
    headers = _relay_actor(db_session, "c-relayexpired")
    escrow = _relay_escrow(job_id="job-relayexpired")

    with patch(RELAY_PATCH) as mock_cls:
        _relay_client_mock(
            mock_cls,
            escrow,
            {"market_job_id": "mktjob_1", "job_id": "job-relayexpired"},
            {"success": True, "refund_tx_hash": "0xref1", "contract_id": "0xc1"},
            market_answer={
                "job_id": "mktjob_1",
                "expires_at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
                "state": "completed",
            },
        )
        response = client.post("/v1/escrow/refund", json={"job_id": "job-relayexpired"}, headers=headers)

    assert response.status_code == 200, (
        f"the post-expiry custody refund must survive: {response.status_code} {response.text[:300]}"
    )
