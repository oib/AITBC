"""B6 F2: ``job_payments.job_id`` UNIQUE and create_payment idempotency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.payments import PaymentService
from coordinator_api.schemas import JobPaymentCreate

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0xF4924759508E420eeD947BD33326731B11c4B7Df"
NODE_WALLET = "0x02B8cC0D4f4d84e5D0a4a4c9a9D04A9C7Dd3Ef01"


@pytest.fixture
def payment_session(db_engine, monkeypatch) -> Session:
    monkeypatch.setenv("NODE_WALLET_ADDRESS", NODE_WALLET)
    with db_engine.begin() as conn:
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_job_payments_job_id ON job_payments (job_id)"))
    with Session(db_engine) as session:
        yield session


def _job(session: Session, job_id: str = "job-f2-uniq") -> Job:
    job = Job(id=job_id, client_id="client-1", state="QUEUED", payload={})
    session.add(job)
    session.commit()
    return job


def _payment_data(job_id: str) -> JobPaymentCreate:
    return JobPaymentCreate(
        job_id=job_id,
        amount=Decimal("0.1"),
        currency="AITBC",
        payment_method="aitbc_token",
        buyer_address=BUYER,
        provider_address=PROVIDER,
        buyer_lock_signature="0xdeadbeef",
        buyer_lock_nonce=7,
    )


def test_unique_job_id_rejects_second_insert(payment_session):
    job = _job(payment_session)
    payment_session.add(JobPayment(job_id=job.id, amount=Decimal("0.1"), status="pending"))
    payment_session.commit()

    payment_session.add(JobPayment(job_id=job.id, amount=Decimal("0.2"), status="failed"))
    with pytest.raises(IntegrityError):
        payment_session.commit()
    payment_session.rollback()


def test_create_reuses_row_after_failed_payment(payment_session):
    """F2 re-inits the sole row instead of inserting a sibling."""
    job = _job(payment_session)
    dead = JobPayment(job_id=job.id, amount=Decimal("0.1"), status="failed")
    payment_session.add(dead)
    payment_session.commit()
    dead_id = dead.id

    service = PaymentService(payment_session)

    async def fake_route_escrow(payment, payment_data, quote):
        payment.status = "escrowed"

    service._route_escrow = fake_route_escrow
    created = asyncio.run(service.create_payment("client-1", job.id, _payment_data(job.id)))

    assert created.id == dead_id
    assert created.status == "escrowed"
    assert len(list(payment_session.execute(select(JobPayment).where(JobPayment.job_id == job.id)).scalars().all())) == 1


def test_stale_pending_reinits_same_row(payment_session):
    job = _job(payment_session)
    orphan = JobPayment(
        job_id=job.id,
        amount=Decimal("0.1"),
        status="pending",
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    payment_session.add(orphan)
    payment_session.commit()
    orphan_id = orphan.id

    service = PaymentService(payment_session)

    async def fake_route_escrow(payment, payment_data, quote):
        payment.status = "escrowed"

    service._route_escrow = fake_route_escrow
    created = asyncio.run(service.create_payment("client-1", job.id, _payment_data(job.id)))

    assert created.id == orphan_id
    assert created.status == "escrowed"
