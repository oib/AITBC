"""#5178: the spot-check verdict is three-valued — match / different / not comparable.

The auditor (node2, 30a751c12a): an empty or differently shaped re-run
counts as proof AGAINST the provider. `_output_text` reads only `output`
or `result.output`; anything it cannot extract becomes "" and the #2690
fail-closed ("empty is never a match") turned "could not compare" into
"compared and different" — the batch refunds the buyer and slashes the
provider's bond even when both miners returned byte-identical text in a
shape the extractor does not read.

Direction (auditor): three verdicts. Only "different" may refund and
slash; "not comparable" goes to the operator. Extraction deliberately
NOT widened — a shape the extractor does not read IS not comparable;
guessing at keys would silently compare the wrong thing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from coordinator_api.contexts.infrastructure.domain import Job
from coordinator_api.contexts.infrastructure.services.spot_check import SpotCheckService


def _make_original(session, result) -> Job:
    job = Job(
        client_id="client-1",
        state="COMPLETED",
        payload={"type": "inference", "prompt": "hello", "model": "llama3.2:3b"},
        constraints={"deterministic_decoding": True},
        ttl_seconds=900,
        requested_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(seconds=900),
        result=result,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _complete(session, original: Job, shadow_result) -> dict:
    svc = SpotCheckService(session)
    shadow = svc.schedule_if_eligible(original)
    shadow.result = shadow_result
    shadow.state = "COMPLETED"
    session.add(shadow)
    session.commit()
    return svc.complete_spot_check(shadow)


OUTPUT_X = {"result": {"status": "completed", "output": "x"}}


# ---------------------------------------------------------------- attack pins


def test_empty_spot_output_is_not_comparable(db_session):
    """Attack 1: the re-run's output is empty — 'could not compare', not
    'different'. Pre-fix match=False sends it to refund+slash."""
    original = _make_original(db_session, OUTPUT_X)
    record = _complete(db_session, original, {"result": {"status": "completed", "output": ""}})
    assert record.get("match") is not False, f"an empty re-run counted as proof against the provider: {record.get('match')}"
    assert record.get("verdict") == "not_comparable"


def test_status_only_spot_is_not_comparable(db_session):
    """Attack 2: the re-run carries only a status, no output key at all."""
    original = _make_original(db_session, OUTPUT_X)
    record = _complete(db_session, original, {"status": "completed"})
    assert record.get("match") is not False
    assert record.get("verdict") == "not_comparable"


def test_both_empty_is_not_comparable(db_session):
    """Attack 3: both sides empty — identical emptiness proves nothing: the
    extraction cannot tell 'both produced nothing' apart from 'both shapes
    unreadable'."""
    original = _make_original(db_session, {"result": {"status": "completed", "output": ""}})
    record = _complete(db_session, original, {"result": {"status": "completed", "output": ""}})
    assert record.get("match") is not False, "two empty outputs counted as a DIFFERENCE — the #2690 inversion"
    assert record.get("verdict") == "not_comparable"


def test_differently_shaped_identical_output_is_not_comparable(db_session):
    """Attack 4: both miners returned byte-identical text under a key the
    extractor does not read (`text`) — not comparable, never a mismatch."""
    original = _make_original(db_session, {"status": "completed", "text": "x"})
    record = _complete(db_session, original, {"status": "completed", "text": "x"})
    assert record.get("match") is not False, "identical outputs in an unreadable shape counted as proof against the provider"
    assert record.get("verdict") == "not_comparable"


@pytest.mark.asyncio
async def test_batch_leaves_not_comparable_for_the_operator(db_engine):
    """Attack 5 (the money path): a dispute whose only evidence is a
    not-comparable re-run must not be refunded or slashed by the batch —
    and the row is named in the answer."""
    from unittest.mock import patch

    from sqlmodel import Session

    from test_s3_auto_adjudicate import _make_completed_shadow, _make_disputed_job

    async def _run_batch(session, refund_mock, slash_mock):
        # mirrored from test_s3_auto_adjudicate's patching shape — test
        # modules are not a package, so helpers cannot be imported across
        # files beyond what already exists on main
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

    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5178-b", "pay-5178-b")
        shadow = _make_completed_shadow(session, job, spot_match=False)
        # reshape the evidence record into the not-comparable verdict
        result = dict(shadow.constraints["spot_check_result"])
        result["match"] = None
        result["verdict"] = "not_comparable"
        shadow.constraints = {**shadow.constraints, "spot_check_result": result}
        session.add(shadow)
        session.commit()

        refund_mock = AsyncMock(return_value=True)
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
        batch = await _run_batch(session, refund_mock, slash_mock)

    assert refund_mock.await_count == 0, "the batch refunded on evidence that proves nothing"
    assert slash_mock.await_count == 0, "the batch slashed a bond on evidence that proves nothing"
    assert batch["total_adjudicated"] == 0
    reasons = [s.get("reason", "") for s in batch["skipped"] if s.get("payment_id") == "pay-5178-b"]
    assert reasons and any("comparable" in r for r in reasons), f"the row is not named with its reason: {batch['skipped']}"


# ------------------------------------------------------------------ controls


def test_identical_output_still_matches(db_session):
    """Control: both non-empty and equal — verdict match, exactly as before."""
    original = _make_original(db_session, OUTPUT_X)
    record = _complete(db_session, original, {"result": {"status": "completed", "output": "x"}})
    assert record.get("match") is True
    assert record.get("verdict") == "match"


def test_genuinely_different_output_is_different(db_session):
    """Control: both non-empty and different — the one verdict that may
    refund and slash."""
    original = _make_original(db_session, OUTPUT_X)
    record = _complete(db_session, original, {"result": {"status": "completed", "output": "y"}})
    assert record.get("match") is False
    assert record.get("verdict") == "different"
