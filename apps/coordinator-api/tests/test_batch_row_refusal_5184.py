"""#5184: one unadjudicable payment must not stop the whole batch.

``auto_adjudicate_disputes`` loops over DISPUTED payments and never
catches a single row's refusal — an EVM rental payment (which this
service can never settle, #3070) or a payment whose release is still
waiting for a block answers 409/425 out of ``refund_payment``, the
exception propagates out of the route, and every payment after it is
never reached — however often the command is repeated.

Done when: the second payment is refunded in all four audit rows.
Direction: leave Ethereum payments out of the query, and record a
refusal as "skipped" with its reason.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job


@pytest.fixture
def adj_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _make_disputed(
    session: Session, job_id: str, payment_id: str, *, payment_method: str = "aitbc_token"
) -> tuple[Job, JobPayment]:
    now = datetime.now(UTC)
    job = Job(
        id=job_id,
        client_id="client-5184",
        state="COMPLETED",
        payload={},
        payment_id=payment_id,
        payment_status="disputed",
        constraints={"bond_required": False},
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-5184",
        amount=1,
        currency="AITBC",
        status="disputed",
        payment_method=payment_method,
        escrow_address="0xtest",
        meta_data={"dispute_reason": "wrong output", "disputed_at": now.isoformat()},
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


def _make_shadow(session: Session, original: Job) -> None:
    """The server-owned shadow job carrying a MISMATCH spot-check result —
    the contradicting re-run the audit's stall rows require."""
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
                # #5192-era composition: production stamps the verdict and
                # both output lengths on every record — the #5206 reader
                # judges verdict-less, length-less records not_comparable and
                # fails closed toward the operator, exactly as designed.
                # A fixture without them pins the harness, not the lane.
                "verdict": "different",
                "original_output_hash": "abc123",
                "spot_output_hash": "def456",
                "original_output_length": 128,
                "spot_output_length": 130,
                "completed_at": now.isoformat(),
            },
        },
        ttl_seconds=original.ttl_seconds,
        requested_at=now,
        expires_at=now,
    )
    session.add(shadow)
    session.commit()


async def _run_batch(session: Session, refund_side_effect) -> dict:
    with (
        patch(
            "coordinator_api.contexts.payments.services.payments.PaymentService.refund_payment",
            new_callable=AsyncMock,
            side_effect=refund_side_effect,
        ),
        patch(
            "coordinator_api.contexts.market.services.bond_slashing.BondSlashingService.slash",
            new_callable=AsyncMock,
        ),
    ):
        from coordinator_api.contexts.infrastructure.routers.admin import auto_adjudicate_disputes

        return await auto_adjudicate_disputes(request=None, session=session, user={"sub": "admin-test"})


@pytest.mark.asyncio
async def test_evm_row_does_not_stall_the_batch(adj_session):
    """ATTACK (audit row 3): an EVM payment with a contradicting re-run
    sits first in keyset order. The service can never settle it — the
    batch must leave it out entirely and refund the row behind it."""
    job_a, _ = _make_disputed(adj_session, "job-5184-a-evm", "pay-5184-a-evm", payment_method="evm")
    _make_shadow(adj_session, job_a)
    job_b, _ = _make_disputed(adj_session, "job-5184-b-normal", "pay-5184-b-normal")
    _make_shadow(adj_session, job_b)

    async def _refund(client_id, job_id, payment_id, reason=None, *, is_admin=False):
        return True

    result = await _run_batch(adj_session, _refund)
    refunded = [e["payment_id"] for e in result["adjudicated"]]
    assert "pay-5184-b-normal" in refunded, (
        f"the row behind the EVM payment was never reached: adjudicated={refunded} skipped={result['skipped']}"
    )
    assert "pay-5184-a-evm" not in refunded


@pytest.mark.asyncio
async def test_inflight_release_refusal_is_skipped_not_fatal(adj_session):
    """ATTACK (audit row 4): the first row's refund refuses with 425 —
    a release still waits for a block. The refusal must be recorded as
    skipped with its reason; the row behind it is still adjudicated."""
    job_a, _ = _make_disputed(adj_session, "job-5184-c-waiting", "pay-5184-c-waiting")
    _make_shadow(adj_session, job_a)
    job_b, _ = _make_disputed(adj_session, "job-5184-d-normal", "pay-5184-d-normal")
    _make_shadow(adj_session, job_b)

    async def _refund(client_id, job_id, payment_id, reason=None, *, is_admin=False):
        if payment_id == "pay-5184-c-waiting":
            raise HTTPException(status_code=425, detail="escrow lock not yet sealed")
        return True

    result = await _run_batch(adj_session, _refund)
    refunded = [e["payment_id"] for e in result["adjudicated"]]
    assert "pay-5184-d-normal" in refunded, f"the row behind the refusing payment was never reached: adjudicated={refunded}"
    skipped_reasons = {e["payment_id"]: e.get("reason", "") for e in result["skipped"]}
    assert "pay-5184-c-waiting" in skipped_reasons, f"the refusal was not recorded as skipped: {result['skipped']}"
    assert "425" in skipped_reasons["pay-5184-c-waiting"] or "not yet sealed" in skipped_reasons["pay-5184-c-waiting"], (
        f"the refusal reason must be carried: {skipped_reasons['pay-5184-c-waiting']!r}"
    )


@pytest.mark.asyncio
async def test_single_normal_row_still_adjudicates(adj_session):
    """CONTROL: the plain path is unchanged — one mismatch row, refund
    settles, adjudicated."""
    job, _ = _make_disputed(adj_session, "job-5184-e-single", "pay-5184-e-single")
    _make_shadow(adj_session, job)

    async def _refund(client_id, job_id, payment_id, reason=None, *, is_admin=False):
        return True

    result = await _run_batch(adj_session, _refund)
    assert result["total_adjudicated"] == 1
    assert result["adjudicated"][0]["payment_id"] == "pay-5184-e-single"


@pytest.mark.asyncio
async def test_pure_evm_dispute_set_scans_nothing(adj_session):
    """CONTROL: a dispute set of only EVM rows is empty as far as this
    service is concerned — nothing scanned, nothing stalled, no error."""
    job_a, _ = _make_disputed(adj_session, "job-5184-f-evm", "pay-5184-f-evm", payment_method="evm")
    _make_shadow(adj_session, job_a)

    async def _refund(client_id, job_id, payment_id, reason=None, *, is_admin=False):
        return True

    result = await _run_batch(adj_session, _refund)
    assert result["total_adjudicated"] == 0
    assert result["scanned"] == 0, f"EVM rows must not even enter the scan: scanned={result['scanned']}"
