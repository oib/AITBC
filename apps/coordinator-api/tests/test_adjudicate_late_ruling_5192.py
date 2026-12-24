"""#5192: the auto-adjudicate batch must read the ruling fresh right before
a refund is sent.

The batch loads a page of disputed rows and processes them one by one. The
in-memory row is the page snapshot: a ruling written mid-batch — while an
earlier row's refund waits out its sealing — never reaches the later rows,
so the batch refunds a dispute the operator has already ruled on. Once that
refund seals, the buyer has the money although the operator decided for the
provider.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from aitbc_shared import JobPayment
from coordinator_api.contexts.infrastructure.domain.job import Job


def _make_disputed_job(
    session: Session, job_id: str, payment_id: str, meta_extra: dict | None = None, bond: bool = False
) -> tuple[Job, JobPayment]:
    now = datetime.now(UTC)
    job = Job(
        id=job_id,
        client_id="client-5177",
        state="COMPLETED",
        payload={},
        payment_id=payment_id,
        payment_status="disputed",
        constraints={"bond_required": bond},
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
                # Production-faithful shape (spot_check.py always stamps all
                # of these): verdict + both lengths. The first draft of this
                # harness omitted them — a pre-#5178 record shape — and the
                # evidence reader correctly judged it not_comparable, so the
                # batch skipped toward the operator and adjudicated nothing.
                # That was a harness artifact, verified against pure main:
                # production rows always carry the full record.
                "spot_check_job_id": "shadow-" + original.id,
                "original_job_id": original.id,
                "match": False,
                "verdict": "different",
                "original_output_hash": "abc123",
                "spot_output_hash": "def456",
                "original_output_length": 9,
                "spot_output_length": 11,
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
async def test_ruling_written_mid_batch_is_seen_before_the_refund(db_engine):
    """Attack pin (the audit's exact repro): two disputes in one page. While
    the first row's refund is in flight, the operator rules 'release' on the
    second — written and committed through a separate session, exactly as the
    operator's own request would. The batch must skip the second row.

    Respin shape note (composition with #5161): the fixtures are deliberately
    NON-bond rows. For bond-required rows the obligation storage of #5161
    commits mid-row, and the commit's object expiry accidentally re-reads the
    page — the audit's hole is closed there by accident, not design. The
    non-bond row never commits mid-row, so the stale snapshot is the live
    attack shape on current main: verified RED against pure main.
    """
    with Session(db_engine) as session:
        job_a, _payment_a = _make_disputed_job(session, "job-5192-aa", "pay-5192-aa")
        _make_completed_shadow(session, job_a)
        job_b, _payment_b = _make_disputed_job(session, "job-5192-zz", "pay-5192-zz")
        _make_completed_shadow(session, job_b)

    ruling_payment_id = "pay-5192-zz"  # literal: the ORM objects detach with their creating session

    async def slow_first_refund(client_id, job_id, payment_id, **kwargs):
        # The audit's exact repro: row A's refund is admitted by the chain but
        # waits out its sealing, so refund_payment answers unsettled — the row
        # is skipped WITHOUT the end-of-row commit whose object expiry is the
        # only thing that ever re-reads the page. While row A's leg waits, the
        # operator rules "release" on row B, committed through its own session
        # exactly as the operator's resolve call would.
        if payment_id != ruling_payment_id:
            with Session(db_engine) as operator_session:
                row = operator_session.get(JobPayment, ruling_payment_id)
                meta = dict(row.meta_data or {})
                meta.update(_ruling("release"))
                row.meta_data = meta
                operator_session.add(row)
                operator_session.commit()
            return False  # admitted but unsealed — no commit in the batch session
        return True

    refund_mock = AsyncMock(side_effect=slow_first_refund)
    slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
    with Session(db_engine) as batch_session:
        await _run_batch(batch_session, refund_mock, slash_mock)

    refunded_ids = [c.args[2] for c in refund_mock.await_args_list]
    assert ruling_payment_id not in refunded_ids, (
        f"the batch refunded a dispute the operator ruled on mid-batch: {refunded_ids}"
    )


@pytest.mark.asyncio
async def test_no_ruling_anywhere_still_refunds_both(db_engine):
    """Control: two unruled mismatch rows are both adjudicated — the fresh
    read must not eat the batch's purpose."""
    with Session(db_engine) as session:
        job_a, _ = _make_disputed_job(session, "job-5192-ca", "pay-5192-ca")
        _make_completed_shadow(session, job_a)
        job_b, _ = _make_disputed_job(session, "job-5192-cz", "pay-5192-cz")
        _make_completed_shadow(session, job_b)

    refund_mock = AsyncMock(return_value=True)
    slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
    with Session(db_engine) as batch_session:
        result = await _run_batch(batch_session, refund_mock, slash_mock)
    assert result["total_adjudicated"] == 2, f"the ordinary batch path regressed: {result['total_adjudicated']}"


@pytest.mark.asyncio
async def test_bond_required_row_also_respects_the_mid_batch_ruling(db_engine):
    """End-truth pin for the bond-required shape: the batch must skip a row
    the operator ruled on mid-batch. On pre-#5192 main this passes for the
    WRONG reason — #5161's obligation commit expires the page objects, an
    accidental rescue that vanishes the day the obligation write moves or
    the obligation already reads fulfilled. Post-fix the deterministic fresh
    re-read owns the skip, so this pin guards the end truth rather than the
    accident.
    """
    with Session(db_engine) as session:
        job_a, _payment_a = _make_disputed_job(session, "job-5192-ba", "pay-5192-ba", bond=True)
        _make_completed_shadow(session, job_a)
        job_b, _payment_b = _make_disputed_job(session, "job-5192-bz", "pay-5192-bz", bond=True)
        _make_completed_shadow(session, job_b)

    ruling_payment_id = "pay-5192-bz"

    async def slow_first_refund(client_id, job_id, payment_id, **kwargs):
        if payment_id != ruling_payment_id:
            with Session(db_engine) as operator_session:
                row = operator_session.get(JobPayment, ruling_payment_id)
                meta = dict(row.meta_data or {})
                meta.update(_ruling("release"))
                row.meta_data = meta
                operator_session.add(row)
                operator_session.commit()
            return False
        return True

    refund_mock = AsyncMock(side_effect=slow_first_refund)
    slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
    with Session(db_engine) as batch_session:
        await _run_batch(batch_session, refund_mock, slash_mock)

    refunded_ids = [c.args[2] for c in refund_mock.await_args_list]
    assert ruling_payment_id not in refunded_ids, (
        f"the batch refunded a bond dispute the operator ruled on mid-batch: {refunded_ids}"
    )
