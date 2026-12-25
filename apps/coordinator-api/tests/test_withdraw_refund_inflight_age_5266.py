# #5266 pins — a refund decision is withdrawable once no refund can still be waiting.

# #5183's mark is right but has no end: ``refund_inflight_first_at`` is stamped
# when a refund leg is admitted-but-unsealed, nothing ever removes it, and the
# withdraw-refund-decision route answers 409 whenever the mark exists — however
# old. The other consumer of the same mark (``ruling_replacement_verdict``)
# already expires it against the mempool-TTL bound: at one day and thirty days
# the ruling can be replaced while the withdrawal stays locked forever, and a
# refund the chain refuses for good strands the escrow with no way to pay the
# provider either.

# The auditor's done-when: the decision can be withdrawn once no refund can
# still be waiting and is still refused while one can; the age counts from the
# latest accepted try, not from the first; tests cover just-sent, older-than-limit,
# and an old first try with a fresh second one. The mempool TTL is one hour and
# the shared bound six — a mark older than the bound means every leg that could
# still seal has long dropped; a fresh mark means the chain answered
# admitted-but-unsealed within the bound and a leg may still be waiting.

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from coordinator_api.models import JobPayment


def _admin_headers() -> dict[str, str]:
    # Inlined rather than imported from the 5205 suite: sibling test-module
    # imports do not resolve under the repo's --import-mode=importlib config
    # in single-file invocations (the six pre-existing users error the same
    # way — the #5264 triage class), and this token helper is three lines.
    from aitbc.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token('admin-1', 'admin')}"}


def _seed(
    db_session,
    payment_id: str,
    *,
    status: str = "settlement_failed",
    decision: dict | None = None,
    inflight_first_at: str | None = None,
) -> JobPayment:
    meta: dict = {}
    if decision is not None:
        meta["refund_decision"] = decision
    if inflight_first_at is not None:
        meta["refund_inflight_first_at"] = inflight_first_at
    payment = JobPayment(
        id=payment_id,
        job_id="job-5266",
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


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class TestWithdrawGateAgesOut:
    """Defect pins: the forever-mark must end."""

    def test_p1_stale_mark_no_longer_locks_the_withdrawal(self, client, db_session):
        # The audit verbatim: the refund was sent once, then refused for good
        # — the mark is a day old, far past the mempool-TTL bound, so no leg
        # can still be waiting. The withdrawal must open.
        _seed(
            db_session,
            "pay-5266-stale",
            decision=_decision(),
            inflight_first_at=_iso(datetime.now(UTC) - timedelta(days=1)),
        )
        resp = _withdraw(client, "pay-5266-stale")
        assert resp.status_code == 200, resp.text

    def test_p2_thirty_day_mark_also_opens(self, client, db_session):
        # The audit's second row: thirty days. Same semantics, wider margin —
        # the forever-lock was measured at both ages on node2.
        _seed(
            db_session,
            "pay-5266-ancient",
            decision=_decision(),
            inflight_first_at=_iso(datetime.now(UTC) - timedelta(days=30)),
        )
        resp = _withdraw(client, "pay-5266-ancient")
        assert resp.status_code == 200, resp.text

    def test_p3_second_try_renews_the_mark(self, client, db_session):
        # The overwrite primitive: an old first try followed by a fresh
        # accepted try must count from the LATEST one. Drive the real stamp
        # path: age the meta backwards by hand, re-stamp through the service,
        # and the mark must come back fresh — first-write-wins leaves it old.
        from coordinator_api.contexts.payments.services.payments import PaymentService

        payment = _seed(
            db_session,
            "pay-5266-renew",
            decision=_decision(),
            inflight_first_at=_iso(datetime.now(UTC) - timedelta(days=1)),
        )
        svc = PaymentService(db_session)
        svc._stamp_refund_inflight("pay-5266-renew")
        db_session.refresh(payment)
        stamped = datetime.fromisoformat(payment.meta_data["refund_inflight_first_at"])
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=UTC)
        assert datetime.now(UTC) - stamped < timedelta(minutes=5), (
            f"the second accepted try must renew the mark — still carrying the day-old first stamp: {stamped}"
        )

    def test_p4_old_first_fresh_second_still_refuses_the_withdrawal(self, client, db_session):
        # The end-to-end composition: the first try is a day old, the second
        # was just accepted — a leg may still be waiting, so the withdrawal
        # stays refused even though the FIRST try would long have aged out.
        from coordinator_api.contexts.payments.services.payments import PaymentService

        _seed(
            db_session,
            "pay-5266-mixed",
            decision=_decision(),
            inflight_first_at=_iso(datetime.now(UTC) - timedelta(days=1)),
        )
        PaymentService(db_session)._stamp_refund_inflight("pay-5266-mixed")
        resp = _withdraw(client, "pay-5266-mixed")
        assert resp.status_code == 409, resp.text


class TestWithdrawGateControls:
    """Controls: behavior correct before and after."""

    def test_c1_just_sent_still_refuses(self, client, db_session):
        # A leg admitted moments ago may still seal — withdrawing now and
        # releasing is the double payment the mark exists to prevent.
        _seed(
            db_session,
            "pay-5266-fresh",
            decision=_decision(),
            inflight_first_at=_iso(datetime.now(UTC)),
        )
        resp = _withdraw(client, "pay-5266-fresh")
        assert resp.status_code == 409, resp.text
        assert "in flight" in resp.json()["detail"]

    def test_c2_no_mark_unchanged(self, client, db_session):
        # No refund was ever sent — nothing can be waiting; the withdrawal
        # shape is byte-identical to the pre-fix contract.
        payment = _seed(db_session, "pay-5266-clean", decision=_decision())
        resp = _withdraw(client, "pay-5266-clean")
        assert resp.status_code == 200, resp.text
        db_session.refresh(payment)
        assert payment.meta_data["refund_decision"].get("withdrawn_at")

    def test_c3_no_decision_still_409(self, client, db_session):
        # The unrelated gate: nothing to withdraw without a decision.
        _seed(db_session, "pay-5266-nodec")
        resp = _withdraw(client, "pay-5266-nodec")
        assert resp.status_code == 409, resp.text
