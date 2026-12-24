"""#5230 (AUDIT-COORD-SECOND-REFUND-DECISION-LOST-1): a refund decided again
after a withdrawal must be stored — and must own the row again.

``_record_refund_decision``'s first-write-wins guard keys on the decision
being a dict — and a WITHDRAWN decision is still a dict (the #5205
withdrawal stamps into it, audit-evidence style). So the operator's second
decision is silently dropped: ``active_refund_decision`` keeps returning
nothing active, the release paths reopen, and the provider is paid over
the operator's live ruling — the exact outcome the decision machinery
exists to prevent.

Done-when pins: the second decision is stored and active; the withdrawn
one survives as superseded evidence; first-write-wins for a LIVE decision
is undiminished.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from coordinator_api.models import JobPayment
from coordinator_api.contexts.payments.services.payments_refund import active_refund_decision
from coordinator_api.contexts.payments.services.payments import PaymentService


def _payment(db_session, meta) -> JobPayment:
    payment = JobPayment(
        job_id="job-5230",
        amount=Decimal("5"),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data=meta,
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    return payment


def _record(service, payment, reason: str) -> None:
    service._record_refund_decision(payment, reason, "admin-op", True)


@pytest.fixture
def service(db_session) -> PaymentService:
    return PaymentService(db_session)


def test_p1_second_decision_after_withdrawal_is_stored(service, db_session):
    """The audit verbatim: decision → withdrawn → decided again. The second
    decision must land as the active one."""
    payment = _payment(
        db_session,
        {
            "refund_decision": {
                "reason": "first ruling — refused for good",
                "decided_at": datetime.now(UTC).isoformat(),
                "decided_by": "admin-op",
                "withdrawn_at": datetime.now(UTC).isoformat(),
                "withdrawn_by": "admin-op",
                "withdraw_reason": "leg could not execute",
            }
        },
    )
    _record(service, payment, "circumstances changed — refund after all")
    active = active_refund_decision(payment.meta_data)
    assert active is not None, "the second decision must be the active one — the withdrawn tombstone is not a decision"
    assert active["reason"] == "circumstances changed — refund after all", active
    assert "withdrawn_at" not in active, "the new decision is live, not pre-withdrawn"


def test_p2_second_decision_owns_the_row_again(service, db_session):
    """The money consequence: after the re-decision, release-path readers
    (which all go through active_refund_decision) see the ruling — the
    provider is NOT paid over it."""
    payment = _payment(
        db_session,
        {
            "refund_decision": {
                "reason": "first",
                "decided_at": datetime.now(UTC).isoformat(),
                "withdrawn_at": datetime.now(UTC).isoformat(),
            }
        },
    )
    # pre-condition: the withdrawn decision owns nothing
    assert active_refund_decision(payment.meta_data) is None
    _record(service, payment, "second ruling")
    assert active_refund_decision(payment.meta_data) is not None, (
        "the row must be refund-owned again — otherwise every release path reopens and the provider is paid"
    )


def test_p3_withdrawn_decision_survives_as_superseded_evidence(service, db_session):
    """The #5205 evidence contract survives the overwrite: the withdrawn
    ruling is archived, not erased."""
    first = {
        "reason": "first ruling",
        "decided_at": datetime.now(UTC).isoformat(),
        "withdrawn_at": datetime.now(UTC).isoformat(),
        "withdraw_reason": "could not execute",
    }
    payment = _payment(db_session, {"refund_decision": dict(first)})
    _record(service, payment, "second ruling")
    superseded = (payment.meta_data or {}).get("refund_decision_superseded") or []
    assert any(s.get("reason") == "first ruling" and s.get("withdrawn_at") for s in superseded), (
        f"the withdrawn ruling must survive as evidence — meta: {payment.meta_data}"
    )


def test_p4_live_decision_still_wins_first_write_control(service, db_session):
    """Control: the original #5160 contract — an ACTIVE decision is never
    overwritten by a re-drive."""
    payment = _payment(
        db_session,
        {
            "refund_decision": {
                "reason": "original ruling",
                "decided_at": datetime.now(UTC).isoformat(),
                "decided_by": "admin-op",
            }
        },
    )
    _record(service, payment, "re-drive noise")
    active = active_refund_decision(payment.meta_data)
    assert active["reason"] == "original ruling", f"first write wins for a live decision — got {active}"


def test_p5_fresh_decision_writes_normally_control(service, db_session):
    """Control: no prior decision — the write lands exactly as before."""
    payment = _payment(db_session, {})
    _record(service, payment, "plain ruling")
    active = active_refund_decision(payment.meta_data)
    assert active is not None and active["reason"] == "plain ruling"
