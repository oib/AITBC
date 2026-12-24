"""#5234 (AUDIT-COORD-WITHDRAW-DECISION-NO-EFFECT-1): withdrawal must un-own
the row end-to-end, and a release blocked by the stored decision must name it.

The auditor's evidence (re-checked on node2):

1. payment `settlement_failed` + operator ruling "refund" + refund refused
   by the node. The operator withdraws the refund decision to pay the
   provider instead — the route answers 200, but the next sweep sends the
   refund again (the RULING still owns the row and re-generates the
   decision), `retry-release` 409s on the ruling, and `resolve` 409s
   because the payment is no longer disputed. The withdrawal is a lie.

2. ruling "refund", then ruling "release" without withdrawing first — the
   answer is 502 "the release did not settle on-chain", but nothing was
   ever sent: the stored refund decision blocks the release inside
   `release_payment` and the answer hides it.

Done-when: after withdraw no refund is sent and a release is possible;
case 2 names the real reason.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal


from coordinator_api.models import JobPayment
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import _operator_ruling

from test_refund_decision_reconciler_5205 import _admin_headers


def _seed(
    db_session,
    payment_id: str,
    *,
    status: str = "settlement_failed",
    ruling: dict | None = None,
    decision: dict | None = None,
) -> JobPayment:
    meta: dict = {}
    if ruling is not None:
        meta["operator_ruling"] = ruling
    if decision is not None:
        meta["refund_decision"] = decision
    payment = JobPayment(
        id=payment_id,
        job_id="job-5234",
        amount=Decimal("5"),
        currency="AITBC",
        status=status,
        payment_method="aitbc_token",
        escrowed_at=datetime.now(UTC),
        meta_data=meta,
    )
    db_session.add(payment)
    db_session.commit()
    return payment


def _refund_ruling() -> dict:
    return {
        "outcome": "refund",
        "reason": "buyer won the dispute",
        "ruled_at": datetime.now(UTC).isoformat(),
        "ruled_by": "admin-1",
    }


def _decision() -> dict:
    return {
        "reason": "operator reviewed",
        "decided_at": datetime.now(UTC).isoformat(),
        "decided_by": "admin-1",
    }


def _withdraw(client, payment_id: str):
    return client.post(
        f"/v1/admin/payments/{payment_id}/withdraw-refund-decision",
        json={"reason": "refund impossible — paying the provider instead"},
        headers=_admin_headers(),
    )


# ---------------------------------------------------------------- case 1


def test_p1_withdraw_takes_back_the_refund_ruling(client, db_session):
    """The audit verbatim: after the withdrawal the refund must STOP — the
    ruling that re-generates the decision is taken back with it (stamped,
    evidence preserved)."""
    payment = _seed(db_session, "pay-5234-a", ruling=_refund_ruling(), decision=_decision())
    resp = _withdraw(client, "pay-5234-a")
    assert resp.status_code == 200, resp.text
    db_session.refresh(payment)
    assert _operator_ruling(payment.meta_data) is None, (
        f"an active refund ruling means the next sweep re-sends the refund — meta: {payment.meta_data}"
    )
    ruling = payment.meta_data["operator_ruling"]
    assert ruling.get("withdrawn_at"), "the ruling survives as evidence, stamped withdrawn"


def test_p2_sweeper_stops_redriving_after_withdrawal(client, db_session):
    """The money consequence: the ruled-settlement_failed verdict no longer
    fires — the row is operator territory again, exactly as the withdrawal
    always promised."""
    payment = _seed(db_session, "pay-5234-b", ruling=_refund_ruling(), decision=_decision())
    resp = _withdraw(client, "pay-5234-b")
    assert resp.status_code == 200, resp.text
    db_session.refresh(payment)
    from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

    verdict = StuckEscrowSweeper._ruled_settlement_failed_verdict(payment)
    assert verdict is None, f"a withdrawn ruling must not re-drive — got {verdict}"


def test_p3_withdraw_without_ruling_unchanged_control(client, db_session):
    """Control: no ruling at all — the withdrawal shape is byte-identical
    to the pre-fix contract."""
    payment = _seed(db_session, "pay-5234-c", decision=_decision())
    resp = _withdraw(client, "pay-5234-c")
    assert resp.status_code == 200, resp.text
    db_session.refresh(payment)
    assert payment.meta_data["refund_decision"].get("withdrawn_at")
    assert "operator_ruling" not in payment.meta_data


def test_p4_release_ruling_not_touched_control(client, db_session):
    """Control: a 'release' ruling is not a refund driver — the withdrawal
    of a stale refund decision must not rewrite it."""
    release_ruling = {**_refund_ruling(), "outcome": "release"}
    payment = _seed(db_session, "pay-5234-d", ruling=release_ruling, decision=_decision())
    resp = _withdraw(client, "pay-5234-d")
    assert resp.status_code == 200, resp.text
    db_session.refresh(payment)
    assert _operator_ruling(payment.meta_data) == "release", "a release ruling stands"
    assert "withdrawn_at" not in payment.meta_data["operator_ruling"]


# ---------------------------------------------------------------- case 2


def test_p5_release_ruling_names_the_stored_decision(client, db_session, monkeypatch):
    """Case 2: a release drive refused by the stored refund decision answers
    409 naming it — never the misleading 502 'did not settle on-chain'."""
    payment = _seed(db_session, "pay-5234-e", status="disputed", decision=_decision())

    from coordinator_api.contexts.infrastructure.services.jobs import JobService
    from coordinator_api.schemas import JobCreate

    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = service.create_job(client_id="client1", req=req)
    job.id = "job-5234"
    job.state = "COMPLETED"
    job.payment_id = "pay-5234-e"
    payment.job_id = "job-5234"
    db_session.add(job)
    db_session.add(payment)
    db_session.commit()

    resp = client.post(
        "/v1/admin/disputes/job-5234/resolve",
        json={"outcome": "release", "reason": "operator reviewed again"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 409, (
        f"expected 409 naming the stored refund decision — got {resp.status_code}: {resp.text[:300]}"
    )
    assert "refund decision" in resp.text.lower() or "refund_decision" in resp.text.lower(), resp.text[:300]
