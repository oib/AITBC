"""#5160: an operator refund of a waiting job is a stored decision, not a hope.

The auditor (23 Dec, #5100 follow-up): `POST /payments/{id}/refund` on a
`pending_acceptance` job stores nothing. When the refund leg is dropped,
the acceptance sweeper releases the escrow to the provider once the window
ends — as if nobody had acted. When it seals late, the release retries
exhaust and the row ends `settlement_failed` with no refund hash. The
chain in both cases contradicts the row, and one call is not enough.

Direction (auditor): store the decision before the send, as resolve_dispute
does with operator_ruling, and let the sweepers finish the refund instead
of releasing. Done-when: rows two and three both end `refunded` with the
refund hash after ONE call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session

from coordinator_api.contexts.payments import acceptance
from coordinator_api.contexts.payments.acceptance import PENDING_ACCEPTANCE
from coordinator_api.contexts.payments.services.acceptance_sweeper import AcceptanceSweeper
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.models import JobPayment
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.schemas import JobCreate


@pytest.fixture
def job_service(db_session):
    from coordinator_api.contexts.infrastructure.services.jobs import JobService

    return JobService(db_session)


class _KeepOpen:
    def __init__(self, session):
        self._session = session

    def __enter__(self):
        return self._session

    def __exit__(self, *exc_info):
        return False


def _expired_waiting_job(job_service, db_session, *, meta_extra=None):
    """A completed job whose payment waits in pending_acceptance with the
    acceptance window already expired."""
    req = JobCreate(
        payload={"type": "inference", "prompt": "test prompt"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = job_service.create_job(client_id="client1", req=req)
    meta = {
        "provider_address": "0x" + "a" * 40,
        acceptance.META_OPENED_AT: (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
        acceptance.META_DEADLINE: (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    }
    if meta_extra:
        meta.update(meta_extra)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("5"),
        currency="AITBC",
        payment_method="aitbc_token",
        status=PENDING_ACCEPTANCE,
        meta_data=meta,
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.state = "COMPLETED"
    job.completed_at = datetime.now(UTC)
    job.payment_id = payment.id
    job.payment_status = PENDING_ACCEPTANCE
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job, payment


def _decision_meta() -> dict:
    return {
        "refund_decision": {
            "reason": "operator reviewed",
            "decided_at": datetime.now(UTC).isoformat(),
            "decided_by": "admin-op",
        }
    }


def _make_job_and_payment(session: Session, job_id: str, payment_id: str) -> None:
    """Create a job, payment and escrow row in the test DB."""
    from aitbc_shared import JobPayment, PaymentEscrow

    client_id = "client-1"
    job = Job(
        id=job_id,
        client_id=client_id,
        state="QUEUED",
        payload={},
        payment_id=payment_id,
        payment_status="escrowed",
        error="TEE attestation required before escrow release",
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=client_id,
        amount=5,
        currency="AITBC",
        status="escrowed",
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=datetime.now(UTC),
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


# ---------------------------------------------------------------- attack pins


@pytest.mark.asyncio
async def test_decided_refund_is_never_released(db_session, job_service, monkeypatch):
    """Attack pin 1: the acceptance window expired AND a refund decision is
    stored — the sweeper must not pay the provider. Pre-fix it releases
    exactly as if nobody had acted."""
    releases: list[str] = []

    async def record_release(self, client_id, job_id, payment_id, reason=None):
        releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_release)
    monkeypatch.setattr(PaymentService, "refund_payment", AsyncMock(return_value=False))

    job, payment = _expired_waiting_job(job_service, db_session, meta_extra=_decision_meta())
    counts = await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()

    assert releases == [], f"the provider was paid despite the stored refund decision: {releases}"
    assert counts["released"] == 0


@pytest.mark.asyncio
async def test_decided_refund_is_redriven_not_released(db_session, job_service, monkeypatch):
    """Attack pin 2: the sweeper FINISHES the decision — re-driving the
    refund with admin authority (idempotent: chain-dedup adopts a late seal,
    a dropped leg is re-sent)."""
    refund_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(PaymentService, "refund_payment", refund_mock)
    monkeypatch.setattr(PaymentService, "release_payment", AsyncMock(return_value=True))

    job, payment = _expired_waiting_job(job_service, db_session, meta_extra=_decision_meta())
    await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()

    assert refund_mock.await_count == 1, "the sweep never re-drove the decided refund"
    kwargs = refund_mock.call_args
    assert kwargs.kwargs.get("is_admin") is True or (len(kwargs.args) >= 5 and kwargs.args[4] is True), (
        f"the re-drive must carry admin authority — the decision was the operator's: {kwargs}"
    )


@pytest.mark.asyncio
async def test_inflight_redrive_leaves_row_held(db_session, job_service, monkeypatch):
    """Attack pin 3: a re-drive that answers inflight again must NOT fall
    through to the release — the money stays locked for the next pass."""
    from coordinator_api.contexts.payments.services.payments_refund import RefundInflight

    releases: list[str] = []

    async def record_release(self, client_id, job_id, payment_id, reason=None):
        releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_release)
    monkeypatch.setattr(
        PaymentService, "refund_payment", AsyncMock(return_value=RefundInflight("job-x", {"status": "pending"}))
    )

    job, payment = _expired_waiting_job(job_service, db_session, meta_extra=_decision_meta())
    counts = await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()

    assert releases == []
    assert counts["released"] == 0


# ------------------------------------------------------------------ controls


@pytest.mark.asyncio
async def test_undecided_expired_window_still_releases(db_session, job_service, monkeypatch):
    """Control: no refund decision — the window expiry releases exactly as
    before. The acceptance mechanism itself is untouched."""
    releases: list[str] = []

    async def record_release(self, client_id, job_id, payment_id, reason=None):
        releases.append(job_id)
        return True

    monkeypatch.setattr(PaymentService, "release_payment", record_release)

    job, payment = _expired_waiting_job(job_service, db_session)
    counts = await AcceptanceSweeper(session_factory=lambda: _KeepOpen(db_session)).run_once()

    assert releases == [job.id]
    assert counts["released"] == 1


@pytest.mark.asyncio
async def test_refund_payment_stores_the_decision_before_the_send(db_engine):
    """Attack pin 4 (the write half): refund_payment on an inflight answer
    must leave the decision in the payment meta — otherwise the late-seal
    and dropped cases owe a finish nothing ever drives."""
    from unittest.mock import patch

    from sqlmodel import Session

    from coordinator_api.contexts.infrastructure.domain.job import Job

    with Session(db_engine) as session:
        _make_job_and_payment(session, "job-5160-w", "pay-5160-w")
        job = session.get(Job, "job-5160-w")
        job.state = "COMPLETED"
        session.add(job)
        session.commit()

        mock_client = AsyncMock()
        mock_client.get.return_value = {"state": "funded"}
        mock_client.post.return_value = {
            "success": False,
            "inflight": True,
            "settlement_status": "inflight",
            "message": "escrow refund leg submitted and admitted; settlement pending seal",
            "refund_tx_hash": "0xinflightrefund",
        }
        with patch("coordinator_api.contexts.payments.services.payments.AsyncAITBCHTTPClient", return_value=mock_client):
            await PaymentService(session).refund_payment(
                "client-1", "job-5160-w", "pay-5160-w", "operator reviewed", is_admin=True
            )
        session.expire_all()
        meta = session.get(JobPayment, "pay-5160-w").meta_data or {}
    decision = meta.get("refund_decision")
    assert isinstance(decision, dict), f"no refund decision stored although the leg is in flight: {meta}"
    assert decision.get("reason") == "operator reviewed"
