"""#3070 CRIT-2: coordinator release/refund must refuse EVM rental payments.

The EVM lane settles participant-side on AIPowerRental — the coordinator
has no escrow leg for it. A ``disputed`` EVM payment is in ``REFUNDABLE_STATES``
and a ``confirmed`` one would otherwise fall through to generic failures;
both routes now fail closed with HTTP 409 instead.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.payments import PaymentService


@pytest.fixture
def payment_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _seed_evm_payment(
    session: Session,
    *,
    payment_status: str,
    job_state: str = "RUNNING",
) -> tuple[Job, JobPayment]:
    job = Job(
        id="job-evm",
        client_id="client-1",
        state=job_state,
        payload={"type": "inference"},
        constraints={},
        payment_id="pay-evm",
        payment_status=payment_status,
        requested_at=datetime.now(UTC) - timedelta(seconds=600),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    payment = JobPayment(
        id="pay-evm",
        job_id="job-evm",
        client_id="client-1",
        amount=Decimal("0.001"),
        currency="AITBC",
        status=payment_status,
        payment_method="evm",
        escrowed_at=None,
        created_at=datetime.now(UTC) - timedelta(seconds=300),
        meta_data={"evm_agreement_id": 42, "evm_contract": "0xRENTAL"},
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


def _seed_token_payment(session: Session) -> tuple[Job, JobPayment]:
    job = Job(
        id="job-token",
        client_id="client-1",
        state="FAILED",
        payload={"type": "inference"},
        constraints={},
        payment_id="pay-token",
        payment_status="escrowed",
        requested_at=datetime.now(UTC) - timedelta(seconds=600),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    payment = JobPayment(
        id="pay-token",
        job_id="job-token",
        client_id="client-1",
        amount=Decimal("0.001"),
        currency="AITBC",
        status="escrowed",
        payment_method="aitbc_token",
        escrowed_at=datetime.now(UTC) - timedelta(seconds=300),
        created_at=datetime.now(UTC) - timedelta(seconds=300),
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


@pytest.mark.parametrize("status", ["confirmed", "disputed", "released"])
def test_refund_evm_payment_is_409(payment_session, status) -> None:
    """Every EVM status — including `disputed`, which sits in REFUNDABLE_STATES —
    is refused before any escrow logic runs."""
    _seed_evm_payment(payment_session, payment_status=status)
    service = PaymentService(payment_session)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service.refund_payment("client-1", "job-evm", "pay-evm", "no", is_admin=True))
    assert exc_info.value.status_code == 409


def test_refund_evm_payment_client_path_is_409(payment_session) -> None:
    _seed_evm_payment(payment_session, payment_status="disputed")
    service = PaymentService(payment_session)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service.refund_payment("client-1", "job-evm", "pay-evm", "no"))
    assert exc_info.value.status_code == 409


@pytest.mark.parametrize("status", ["confirmed", "disputed"])
def test_release_evm_payment_is_409(payment_session, status) -> None:
    """`disputed` is in HELD_STATES and would otherwise reach the escrow
    release path; `confirmed` fails closed the same way for clarity."""
    _seed_evm_payment(payment_session, payment_status=status, job_state="COMPLETED")
    service = PaymentService(payment_session)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service.release_payment("client-1", "job-evm", "pay-evm"))
    assert exc_info.value.status_code == 409


def test_non_evm_payment_is_not_blocked_by_the_guard(payment_session) -> None:
    """Control: the guard discriminates on payment_method — an aitbc_token
    payment passes it untouched (no HTTPException at all)."""
    from coordinator_api.contexts.payments.services.payments_helpers import _reject_evm_coordinator_settlement

    _job, token = _seed_token_payment(payment_session)
    _reject_evm_coordinator_settlement(token)  # must not raise

    _job2, evm_payment = _seed_evm_payment(payment_session, payment_status="disputed")
    with pytest.raises(HTTPException) as exc_info:
        _reject_evm_coordinator_settlement(evm_payment)
    assert exc_info.value.status_code == 409
