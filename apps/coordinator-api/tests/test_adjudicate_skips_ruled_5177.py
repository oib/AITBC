"""#5177: auto-adjudication must not overrule a stored operator ruling.

The auditor (node2, 30a751c12a): operator rules "release" on a disputed
payment whose re-run contradicts the result; the release is still in
flight or dropped; a later auto-adjudicate batch finds the payment still
DISPUTED (it never reads the stored ruling), refunds the buyer against
the ruling and slashes the provider's bond. The 24h sweep already
follows the stored ruling — the batch must leave ruled rows alone and
name them in the answer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job


def _make_disputed_job(
    session: Session, job_id: str, payment_id: str, meta_extra: dict | None = None
) -> tuple[Job, JobPayment]:
    now = datetime.now(UTC)
    job = Job(
        id=job_id,
        client_id="client-5177",
        state="COMPLETED",
        payload={},
        payment_id=payment_id,
        payment_status="disputed",
        constraints={"bond_required": True},
    )
    meta = {"dispute_reason": "wrong output", "disputed_at": now.isoformat()}
    if meta_extra:
        meta.update(meta_extra)
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-5177",
        amount=1,
        currency="AITBC",
        status="disputed",
        escrow_address="0xtest",
        meta_data=meta,
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


def _make_completed_shadow(session: Session, original: Job) -> Job:
    now = datetime.now(UTC)
    shadow = Job(
        id="shadow-" + original.id,
        client_id=original.client_id,
        state="COMPLETED",
        payload=original.payload,
        constraints={
            "shadow_mode": True,
            "spot_check_for": original.id,
            "deterministic_decoding": True,
            "spot_check_result": {
                "spot_check_job_id": "shadow-" + original.id,
                "original_job_id": original.id,
                "match": False,
                "original_output_length": 100,
                "spot_output_length": 90,
                "original_output_hash": "abc123",
                "spot_output_hash": "def456",
                "completed_at": now.isoformat(),
            },
        },
        ttl_seconds=original.ttl_seconds,
        requested_at=now,
        expires_at=now,
    )
    session.add(shadow)
    session.commit()
    return shadow


def _ruling(outcome: str) -> dict:
    return {
        "operator_ruling": {
            "outcome": outcome,
            "reason": "operator reviewed manually",
            "ruled_at": datetime.now(UTC).isoformat(),
            "ruled_by": "admin-op",
        }
    }


async def _run_batch(session: Session, refund_mock: AsyncMock, slash_mock: AsyncMock):
    with (
        patch(
            "coordinator_api.contexts.payments.services.payments.PaymentService.refund_payment",
            refund_mock,
        ),
        patch(
            "coordinator_api.contexts.market.services.bond_slashing.BondSlashingService.slash",
            slash_mock,
        ),
    ):
        from coordinator_api.contexts.infrastructure.routers.admin import auto_adjudicate_disputes

        return await auto_adjudicate_disputes(request=None, session=session, user={"sub": "admin-test"})


@pytest.mark.asyncio
async def test_ruled_release_row_is_not_refunded(db_engine):
    """Attack pin 1: a payment the operator ruled 'release' must not be
    refunded by the batch — pre-fix the batch refunds it against the ruling."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5177-a1", "pay-5177-a1", _ruling("release"))
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "slash submitted", "pending_id": "p1"})
        result = await _run_batch(session, refund_mock, slash_mock)
    assert result["total_adjudicated"] == 0, f"the batch adjudicated a payment the operator ruled on: {result['adjudicated']}"


@pytest.mark.asyncio
async def test_ruled_release_row_never_calls_refund(db_engine):
    """Attack pin 2 (the money path): refund_payment is never even invoked
    for the ruled row, and neither is the slash."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5177-a2", "pay-5177-a2", _ruling("release"))
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "slash submitted", "pending_id": "p1"})
        await _run_batch(session, refund_mock, slash_mock)
    assert refund_mock.await_count == 0, "refund_payment was called on a payment with a stored ruling"
    assert slash_mock.await_count == 0, "the provider's bond was slashed against the operator's release ruling"


@pytest.mark.asyncio
async def test_ruled_row_is_named_in_the_skipped_answer(db_engine):
    """The skipped ruling rows must be named in the answer — a silent skip
    hides the very rows the operator acted on."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5177-named", "pay-5177-named", _ruling("release"))
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
        result = await _run_batch(session, refund_mock, slash_mock)
    reasons = [s.get("reason", "") for s in result["skipped"] if s.get("payment_id") == "pay-5177-named"]
    assert reasons and any("ruling" in r for r in reasons), (
        f"the ruled row is not named with its reason in the answer: {result['skipped']}"
    )


@pytest.mark.asyncio
async def test_ruled_refund_row_also_skipped(db_engine):
    """A ruling in EITHER direction owns the row — the sweep re-drives it;
    the batch keeps out."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5177-rf", "pay-5177-rf", _ruling("refund"))
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
        result = await _run_batch(session, refund_mock, slash_mock)
    assert result["total_adjudicated"] == 0
    assert refund_mock.await_count == 0


@pytest.mark.asyncio
async def test_unruled_mismatch_still_adjudicates(db_engine):
    """Control: no ruling + mismatch evidence — the batch refunds and
    slashes exactly as before."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5177-ctl", "pay-5177-ctl")
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
        result = await _run_batch(session, refund_mock, slash_mock)
    assert result["total_adjudicated"] == 1
    assert refund_mock.await_count == 1
