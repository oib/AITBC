"""#3866 MEM-ADMIN-ADJUDICATE-1: auto-adjudicate must be bounded and batched.

POST /v1/admin/disputes/auto-adjudicate used to append every skipped and
adjudicated row to unbounded result lists and run session.get(Job) +
get_dispute_evidence per payment — N+1 queries over the whole DISPUTED set.
The pins assert (a) a per-invocation scan cap with exact counts and bounded
sample arrays, and (b) job/evidence retrieval batched per keyset page.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.routers.admin import (
    _DISPUTE_RESULT_SAMPLE,
    _DISPUTE_SCAN_LIMIT,
    auto_adjudicate_disputes,
)


@pytest.fixture
def adjudicate_session(db_engine) -> Session:
    with Session(db_engine) as session:
        yield session


def _disputed_payment(session: Session, idx: int, job_id: str | None = None) -> JobPayment:
    payment = JobPayment(
        id=f"pay-bound-{idx:05d}",
        job_id=job_id if job_id is not None else f"job-missing-{idx:05d}",
        client_id="client-bound",
        amount=1,
        currency="AITBC",
        status="disputed",
        escrow_address="0xtest",
    )
    session.add(payment)
    return payment


def _counting_execute(session: Session) -> list:
    """Wrap session.execute, recording every statement issued."""
    real_execute = session.execute
    calls: list = []

    def spy(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("statement"))
        return real_execute(*args, **kwargs)

    session.execute = spy  # type: ignore[method-assign]
    return calls


@pytest.mark.asyncio
async def test_scan_capped_and_result_arrays_bounded(adjudicate_session):
    """More DISPUTED rows than the per-call cap → bounded work, exact counts."""
    total = _DISPUTE_SCAN_LIMIT + 25
    for i in range(total):
        _disputed_payment(adjudicate_session, i)
    adjudicate_session.commit()

    calls = _counting_execute(adjudicate_session)
    result = await auto_adjudicate_disputes(
        request=None,
        session=adjudicate_session,
        user={"sub": "admin-test"},
    )

    assert result["scanned"] == _DISPUTE_SCAN_LIMIT
    assert result["truncated"] is True
    assert result["total_disputed"] == total
    # Every scanned row was skipped (jobs do not exist); counts stay exact
    # while the returned arrays stay bounded.
    assert result["total_skipped"] == _DISPUTE_SCAN_LIMIT
    assert result["total_adjudicated"] == 0
    assert len(result["skipped"]) <= _DISPUTE_RESULT_SAMPLE
    assert len(result["adjudicated"]) <= _DISPUTE_RESULT_SAMPLE
    # Batched: a handful of queries per 500-row page, not per-row lookups.
    assert len(calls) <= (_DISPUTE_SCAN_LIMIT // 500 + 1) * 4


@pytest.mark.asyncio
async def test_jobs_and_evidence_fetched_in_batches(adjudicate_session):
    """Disputed jobs without evidence: jobs + shadow jobs load per page."""
    n = 60
    now = datetime.now(UTC)
    for i in range(n):
        job = Job(
            id=f"job-bound-{i:03d}",
            client_id="client-bound",
            state="COMPLETED",
            payload={},
            payment_id=f"pay-ev-{i:03d}",
            payment_status="disputed",
            constraints={},
        )
        payment = JobPayment(
            id=f"pay-ev-{i:03d}",
            job_id=job.id,
            client_id="client-bound",
            amount=1,
            currency="AITBC",
            status="disputed",
            escrow_address="0xtest",
            meta_data={"disputed_at": now.isoformat()},
        )
        adjudicate_session.add(job)
        adjudicate_session.add(payment)
    adjudicate_session.commit()

    calls = _counting_execute(adjudicate_session)
    result = await auto_adjudicate_disputes(
        request=None,
        session=adjudicate_session,
        user={"sub": "admin-test"},
    )

    assert result["total_skipped"] == n
    assert result["total_adjudicated"] == 0
    assert all("no spot-check evidence" in s["reason"] for s in result["skipped"])
    # One page: count + payments page + jobs IN() + shadow IN() ≈ 4 queries,
    # versus ~3 per row before the fix.
    assert len(calls) <= 6
