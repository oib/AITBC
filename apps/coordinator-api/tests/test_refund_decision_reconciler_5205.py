"""#5205: the settlement reconciler must not pay the provider over a stored
operator refund decision.

The auditor (23 Dec, follow-up to #5160): `refund_decision` is read in one
place only (the acceptance sweeper). The settlement reconciler releases
every finished job whose payment is escrowed for more than 120 s, and
`release_payment` itself does not check the decision — so a job whose
waiting time is 0/disabled/failed-to-open gets paid out to the provider
although the operator decided to refund the buyer. If the operator's
refund transaction is then dropped, the release is the only one left.

Wants, pinned:

- the check sits in `release_payment`, so every way of releasing respects it;
- the settlement reconciler finishes the refund instead;
- the operator can withdraw a decision refused for good — and a withdrawn
  decision stops owning the row everywhere.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from coordinator_api.contexts.payments.services.payments import PaymentService as ReleaseService
from coordinator_api.contexts.payments.services.settlement_reconciler import SettlementReconciler


def _decision(**extra) -> dict:
    d = {
        "reason": "operator reviewed",
        "decided_at": datetime.now(UTC).isoformat(),
        "decided_by": "admin-op",
    }
    d.update(extra)
    return d


# ---------------------------------------------------------------- want 1: the gate in release_payment


@pytest.mark.asyncio
async def test_release_payment_refuses_with_stored_decision():
    """Attack pin — the audit's root want: every way of releasing respects a
    stored refund decision. The harness arms every later gate so the release
    WOULD go through: pre-fix it does (the audit's repro exactly), post-fix
    the decision gate must fire first — before even the attempt budget is
    claimed."""
    session = MagicMock()
    payment = SimpleNamespace(
        id="pay-5205",
        job_id="job-5205",
        status="escrowed",
        payment_method="aitbc_token",
        meta_data={"refund_decision": _decision()},
    )
    job = SimpleNamespace(id="job-5205", state="COMPLETED", client_id="client-1")
    session.get = MagicMock(side_effect=lambda model, _id: payment if "pay" in str(_id) else job)

    service = ReleaseService(session)
    service._require_owned_job = MagicMock(return_value=job)
    service._claim_release_attempt = AsyncMock(return_value=(payment.meta_data, 1))
    service._get_receipt_of_record = MagicMock(return_value={"zk_status": "verified", "computation_correct": True})
    service._end_425_streak = MagicMock()
    service._submit_release = AsyncMock(return_value=True)
    service._release_deferral_exit = AsyncMock(return_value=False)

    released = await service.release_payment("client-1", "job-5205", "pay-5205", reason="Settlement reconciliation retry")

    assert released is False, "release went through over a stored refund decision — the audit's repro exactly"
    service._claim_release_attempt.assert_not_called()


@pytest.mark.asyncio
async def test_release_payment_ignores_withdrawn_decision():
    """Companion to want 3: once the operator withdraws the decision it no
    longer owns the row — the release gate must pass it by. (The release
    itself is not chain-driven here; the pin stops at the gate — a withdrawn
    decision reaching the attempt-claim proves the gate open.)"""
    MagicMock()
    payment = SimpleNamespace(
        id="pay-5205w",
        job_id="job-5205w",
        status="escrowed",
        meta_data={"refund_decision": _decision(withdrawn_at=datetime.now(UTC).isoformat())},
    )

    # Gate-open probe: a payment the release path rejects for an UNRELATED
    # early reason (job mismatch) proves nothing; instead check the helper
    # the gate must use — withdrawn decisions are inactive.
    from coordinator_api.contexts.payments.services.payments_refund import active_refund_decision

    assert active_refund_decision(payment.meta_data) is None
    assert active_refund_decision({"refund_decision": _decision()}) is not None
    assert active_refund_decision({}) is None
    assert active_refund_decision(None) is None


# ---------------------------------------------------------------- want 2: the reconciler finishes the refund


def _recon_job(job_id="job-5205", payment_id="pay-5205"):
    return SimpleNamespace(id=job_id, client_id="client-1", payment_id=payment_id, payment_status="escrowed")


from contextlib import contextmanager


@contextmanager
def _fake_session(jobs, payment=None):
    session = MagicMock()
    session.execute.return_value.scalars.return_value.all.return_value = jobs
    if payment is not None:
        session.get = MagicMock(return_value=payment)
    yield session


@pytest.mark.asyncio
async def test_reconciler_finishes_the_refund_instead_of_releasing():
    """Attack pin — the audit's repro row: job finished, payment escrowed,
    operator refund stored and answered 'waiting for its block'. The
    reconciler must drive the refund, never the release."""
    job = _recon_job()
    payment = SimpleNamespace(
        id="pay-5205",
        job_id="job-5205",
        status="escrowed",
        payment_method="aitbc_token",
        meta_data={"refund_decision": _decision()},
    )
    reconciler = SettlementReconciler(session_factory=lambda: _fake_session([job], payment))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        svc.return_value.refund_payment = AsyncMock(return_value=True)
        counts = await reconciler.run_once()
        svc.return_value.refund_payment.assert_called()
        svc.return_value.release_payment.assert_not_called()

    assert counts.get("refunded", 0) == 1, counts
    assert counts.get("settled", 0) == 0, counts


@pytest.mark.asyncio
async def test_reconciler_still_releases_without_a_decision(monkeypatch):
    """Control — the audit's first repro row keeps its meaning: no decision,
    the release runs.

    #5135 respin: the window is switched off explicitly so this control
    isolates decision logic from window logic. With the deployment-default
    window on, a never-windowed escrowed row is now correctly handed to the
    acceptance sweeper before release logic ever runs — that composed truth
    is pinned in test_reconciler_window_skip_5135.py. (Pre-stamping deadline
    evidence is NOT an alternative here: #5135 hands evidence-bearing rows
    to the sweeper as well, preserving their deadline — release from the
    reconciler only happens with the window off.)
    """
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "0")
    job = _recon_job("job-ctl", "pay-ctl")
    payment = SimpleNamespace(id="pay-ctl", job_id="job-ctl", status="escrowed", meta_data={})
    reconciler = SettlementReconciler(session_factory=lambda: _fake_session([job], payment))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        svc.return_value.refund_payment = AsyncMock(return_value=True)
        counts = await reconciler.run_once()
        svc.return_value.release_payment.assert_called()
        svc.return_value.refund_payment.assert_not_called()

    assert counts.get("settled", 0) == 1, counts


@pytest.mark.asyncio
async def test_reconciler_releases_past_a_withdrawn_decision(monkeypatch):
    """Want 3 at the reconciler: a withdrawn decision stops owning the row —
    the release runs again, and no refund is re-driven on every sweep.

    #5135 respin: window explicitly off — see the companion control above.
    """
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "0")
    job = _recon_job("job-wd", "pay-wd")
    payment = SimpleNamespace(
        id="pay-wd",
        job_id="job-wd",
        status="escrowed",
        meta_data={"refund_decision": _decision(withdrawn_at=datetime.now(UTC).isoformat())},
    )
    reconciler = SettlementReconciler(session_factory=lambda: _fake_session([job], payment))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        svc.return_value.refund_payment = AsyncMock(return_value=True)
        counts = await reconciler.run_once()
        svc.return_value.release_payment.assert_called()
        svc.return_value.refund_payment.assert_not_called()

    assert counts.get("settled", 0) == 1, counts


# ---------------------------------------------------------------- want 3: the withdraw route


def _seed_payment_with_decision(db_session, payment_id: str, *, decision_extra=None, tx_hash=None):
    from aitbc_shared import JobPayment

    decision = _decision(**(decision_extra or {}))
    payment = JobPayment(
        id=payment_id,
        job_id="job-route-5205",
        client_id="client-1",
        amount=Decimal("5"),
        currency="AITBC",
        status="escrowed",
        payment_method="aitbc_token",
        escrowed_at=datetime.now(UTC),
        meta_data={"refund_decision": decision},
    )
    if tx_hash:
        payment.refund_transaction_hash = tx_hash
    db_session.add(payment)
    db_session.commit()
    return payment


def _admin_headers() -> dict[str, str]:
    from aitbc.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token('admin-1', 'admin')}"}


def test_withdraw_route_stamps_the_decision(client, db_session):
    """Happy path — the operator withdraws; the decision stays as evidence
    but inactive, and release paths reopen."""
    payment = _seed_payment_with_decision(db_session, "pay-wd-route")
    resp = client.post(
        "/v1/admin/payments/pay-wd-route/withdraw-refund-decision",
        json={"reason": "refund impossible — escrow contract gone"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 200, resp.text
    db_session.refresh(payment)
    decision = payment.meta_data["refund_decision"]
    assert decision.get("withdrawn_at"), decision
    assert decision.get("withdrawn_by") == "admin-1"
    # and the row is no longer owned by the decision
    from coordinator_api.contexts.payments.services.payments_refund import active_refund_decision

    assert active_refund_decision(payment.meta_data) is None


def test_withdraw_route_refuses_without_active_decision(client, db_session):
    """Nothing to withdraw — no repeat withdrawals, no phantom answers."""
    _seed_payment_with_decision(db_session, "pay-wd-none", decision_extra={"withdrawn_at": datetime.now(UTC).isoformat()})
    resp = client.post(
        "/v1/admin/payments/pay-wd-none/withdraw-refund-decision",
        json={"reason": "second withdrawal"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 409, resp.text


def test_withdraw_route_refuses_while_refund_hash_live(client, db_session):
    """A recorded refund hash means the leg may still seal — withdrawing
    here and releasing is the double payment."""
    _seed_payment_with_decision(db_session, "pay-wd-hash", tx_hash="0x" + "ab" * 32)
    resp = client.post(
        "/v1/admin/payments/pay-wd-hash/withdraw-refund-decision",
        json={"reason": "operator impatient"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 409, resp.text
    assert "hash" in resp.json()["detail"]


def test_withdraw_route_refuses_while_inflight(client, db_session):
    """The #5183 inflight marker is equally blocking — forward-compatible
    with the unlanded ruling-chain work."""
    payment = _seed_payment_with_decision(db_session, "pay-wd-inflight")
    meta = dict(payment.meta_data)
    meta["refund_inflight_first_at"] = datetime.now(UTC).isoformat()
    payment.meta_data = meta
    db_session.add(payment)
    db_session.commit()
    resp = client.post(
        "/v1/admin/payments/pay-wd-inflight/withdraw-refund-decision",
        json={"reason": "operator impatient"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 409, resp.text


def test_withdraw_route_requires_reason(client, db_session):
    """Operator accountability — like the write-off doctrine."""
    _seed_payment_with_decision(db_session, "pay-wd-norsn")
    resp = client.post(
        "/v1/admin/payments/pay-wd-norsn/withdraw-refund-decision",
        json={"reason": ""},
        headers=_admin_headers(),
    )
    assert resp.status_code == 422, resp.text


def test_withdraw_route_404_unknown_payment(client):
    resp = client.post(
        "/v1/admin/payments/pay-nonexistent/withdraw-refund-decision",
        json={"reason": "anything"},
        headers=_admin_headers(),
    )
    assert resp.status_code == 404, resp.text
