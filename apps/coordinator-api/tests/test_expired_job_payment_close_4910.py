"""#4910: an expired job must not leave its never-escrowed payment ``pending``.

Both expiry paths — ``JobService._ensure_not_expired`` (read-triggered) and
``StaleJobReaper._expire`` (scheduled) — now close a ``pending``
``JobPayment`` that carries no escrow lock tx: no funds ever moved, so the
honest terminal is ``failed``. ``escrowed`` rows keep funds and stay for
StuckEscrowSweeper's refund path; a ``pending`` row with
``escrow_lock_tx_hash`` has a lock in flight and is left alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.stale_job_reaper import StaleJobReaper


def _job_with_pending_payment(
    session: Session,
    job_id: str,
    *,
    link_payment: bool = True,
    payment_status: str = "pending",
    meta_data: dict | None = None,
) -> tuple[Job, JobPayment]:
    job = Job(
        id=job_id,
        client_id="client-4910",
        state="QUEUED",
        payload={},
        expires_at=(datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None),
    )
    session.add(job)
    session.commit()
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("0.001"),
        currency="AITBC",
        status=payment_status,
        meta_data=meta_data,
    )
    if payment_status == "escrowed":
        payment.escrowed_at = datetime.now(UTC)
    session.add(payment)
    session.commit()
    if link_payment:
        job.payment_id = payment.id
        job.payment_status = "pending"
        session.add(job)
        session.commit()
    return job, payment


@pytest.mark.unit
def test_reaper_expires_job_and_closes_pending_payment(db_engine) -> None:
    with Session(db_engine) as session:
        job, payment = _job_with_pending_payment(session, "exp-reaper")
        job_id, payment_id = job.id, payment.id  # run_once closes the shared session — capture ids first
        reaper = StaleJobReaper(session_factory=lambda: session, batch_size=10)
        counts = reaper.run_once()
        assert counts["ttl_expired"] == 1
        row = session.get(Job, job_id)
        pay = session.get(JobPayment, payment_id)
        assert row is not None and row.state == "EXPIRED"
        assert row.payment_status == "failed"
        assert pay is not None and pay.status == "failed"


@pytest.mark.unit
def test_ensure_not_expired_closes_pending_payment(db_session) -> None:
    job, payment = _job_with_pending_payment(db_session, "exp-inline")
    service = JobService(db_session)
    expired = service.get_job(job.id)
    assert expired.state == "EXPIRED"
    pay = db_session.get(JobPayment, payment.id)
    assert pay is not None and pay.status == "failed"
    assert expired.payment_status == "failed"


@pytest.mark.unit
def test_escrowed_payment_survives_job_expiry(db_engine) -> None:
    """Funds-locked rows belong to the stuck-escrow refund path, not this close."""
    with Session(db_engine) as session:
        job, payment = _job_with_pending_payment(session, "exp-escrowed", payment_status="escrowed")
        payment_id = payment.id
        job.payment_status = "escrowed"
        session.add(job)
        session.commit()
        reaper = StaleJobReaper(session_factory=lambda: session, batch_size=10)
        reaper.run_once()
        pay = session.get(JobPayment, payment_id)
        assert pay is not None and pay.status == "escrowed"


@pytest.mark.unit
def test_pending_payment_with_escrow_tx_hash_survives(db_engine) -> None:
    """A lock tx in flight must not be closed out from under the chain."""
    with Session(db_engine) as session:
        job, payment = _job_with_pending_payment(
            session,
            "exp-lock-inflight",
            meta_data={"escrow_lock_tx_hash": "0x" + "cd" * 32},
        )
        payment_id = payment.id
        reaper = StaleJobReaper(session_factory=lambda: session, batch_size=10)
        reaper.run_once()
        pay = session.get(JobPayment, payment_id)
        assert pay is not None and pay.status == "pending"


@pytest.mark.unit
def test_expiry_without_payment_row_is_clean(db_engine) -> None:
    with Session(db_engine) as session:
        job = Job(
            id="exp-no-payment",
            client_id="client-4910",
            state="QUEUED",
            payload={},
            expires_at=(datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None),
        )
        session.add(job)
        session.commit()
        reaper = StaleJobReaper(session_factory=lambda: session, batch_size=10)
        counts = reaper.run_once()
        assert counts["ttl_expired"] == 1
        assert counts["failed"] == 0
        assert session.get(Job, "exp-no-payment").state == "EXPIRED"


@pytest.mark.unit
def test_payment_found_by_job_id_when_link_missing(db_engine) -> None:
    """job.payment_id unset still closes the row keyed by job_payments.job_id."""
    with Session(db_engine) as session:
        job, payment = _job_with_pending_payment(session, "exp-unlinked", link_payment=False)
        payment_id = payment.id
        assert job.payment_id is None
        reaper = StaleJobReaper(session_factory=lambda: session, batch_size=10)
        reaper.run_once()
        pay = session.get(JobPayment, payment_id)
        assert pay is not None and pay.status == "failed"
