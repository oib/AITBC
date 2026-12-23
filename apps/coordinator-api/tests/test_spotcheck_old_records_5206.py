"""#5206: repeat runs stored BEFORE #5178 must not convict the provider.

Pre-#5178 records carry no ``verdict`` — only ``match: false``, also when
one of the two outputs was empty (the exact fault #5178 fixed for new
records). The automatic ruling reads ``match: false`` as proof: the buyer
is refunded and the provider's bond cut, although the re-run may simply
have come back empty. The auditor's repro: an old record with an empty
repeat run refunded 1 and cut 1 bond.

Wanted and pinned: a record without ``verdict`` is judged by its stored
lengths (``original_output_length``/``spot_output_length``, present since
the feature's first day) — if one is 0, the row is left for the operator.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.routers.admin import auto_adjudicate_disputes


def _seed(session: Session, suffix: str, record: dict) -> None:
    """A disputed payment + original job + completed shadow whose
    spot_check_result is exactly ``record``."""
    job = Job(
        id=f"job-5206-{suffix}",
        client_id="client-1",
        state="COMPLETED",
        payload={},
        payment_id=f"pay-5206-{suffix}",
        payment_status="disputed",
    )
    shadow = Job(
        id=f"shadow-5206-{suffix}",
        client_id="coordinator",
        state="COMPLETED",
        payload={},
        constraints={
            "shadow_mode": True,
            "spot_check_for": job.id,
            "spot_check_result": record,
        },
    )
    payment = JobPayment(
        id=f"pay-5206-{suffix}",
        job_id=job.id,
        client_id="client-1",
        amount=Decimal("5"),
        currency="AITBC",
        status="disputed",
        escrow_address="0xtest",
    )
    session.add(job)
    session.add(shadow)
    session.add(payment)
    session.commit()


def _record(suffix: str, *, match, verdict=..., orig_len=100, spot_len=100) -> dict:
    """A spot_check_result. ``verdict=...`` omits the key entirely — the
    pre-#5178 shape."""
    rec = {
        "match": match,
        "original_output_hash": "hash-orig",
        "spot_output_hash": "hash-spot",
        "spot_check_job_id": f"shadow-5206-{suffix}",
        "original_job_id": f"job-5206-{suffix}",
        "completed_at": datetime.now(UTC).isoformat(),
        "original_output_length": orig_len,
        "spot_output_length": spot_len,
    }
    if verdict is not ...:
        rec["verdict"] = verdict
    return rec


async def _run_adjudicate(session: Session) -> dict:
    # Patch the settlement METHODS, not the class — the evidence extraction
    # (get_dispute_evidence_map) must stay real or nothing ever adjudicates.
    from coordinator_api.contexts.payments.services.payments import PaymentService

    with patch.object(PaymentService, "refund_payment", AsyncMock(return_value=True)):
        with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as bond:
            bond.return_value.slash = AsyncMock(return_value=True)
            result = await auto_adjudicate_disputes(
                request=None,
                session=session,
                user={"sub": "admin-test"},
            )
    return result


@pytest.mark.asyncio
async def test_old_record_empty_repeat_is_left_for_the_operator(db_engine):
    """Attack pin — the audit's repro row: pre-#5178 record, no verdict,
    match false, repeat run empty (spot length 0). Must NOT refund, must
    NOT slash."""
    with Session(db_engine) as session:
        _seed(session, "oldempty", _record("oldempty", match=False, orig_len=100, spot_len=0))
        result = await _run_adjudicate(session)
    assert result["total_adjudicated"] == 0, f"an empty repeat run convicted the provider: {result['adjudicated']}"


@pytest.mark.asyncio
async def test_old_record_original_empty_is_left_for_the_operator(db_engine):
    """The mirror shape: the ORIGINAL output was empty — equally not a
    comparison."""
    with Session(db_engine) as session:
        _seed(session, "oldorig", _record("oldorig", match=False, orig_len=0, spot_len=80))
        result = await _run_adjudicate(session)
    assert result["total_adjudicated"] == 0, f"an empty original convicted the provider: {result['adjudicated']}"


@pytest.mark.asyncio
async def test_old_record_genuine_difference_still_adjudicates(db_engine):
    """Control — pre-#5178 record, both outputs non-empty, match false:
    byte-difference is real evidence and the auto-ruling still fires."""
    with Session(db_engine) as session:
        _seed(session, "olddiff", _record("olddiff", match=False, orig_len=100, spot_len=90))
        result = await _run_adjudicate(session)
    assert result["total_adjudicated"] == 1, f"a genuine difference stopped convicting: {result}"


@pytest.mark.asyncio
async def test_new_record_verdict_shapes_unchanged(db_engine):
    """Control — #5178's own contract holds: not_comparable skips, different
    convicts, for records written after the fix."""
    with Session(db_engine) as session:
        _seed(session, "newnc", _record("newnc", match=False, verdict="not_comparable", orig_len=100, spot_len=0))
        result = await _run_adjudicate(session)
    assert result["total_adjudicated"] == 0


@pytest.mark.asyncio
async def test_missing_lengths_fail_closed(db_engine):
    """A corrupt old record without lengths at all can prove nothing —
    fail closed toward the operator, never guess against the provider."""
    with Session(db_engine) as session:
        rec = _record("nolengths", match=False)
        del rec["original_output_length"]
        del rec["spot_output_length"]
        _seed(session, "nolengths", rec)
        result = await _run_adjudicate(session)
    assert result["total_adjudicated"] == 0, f"a lengthless record convicted the provider: {result['adjudicated']}"
