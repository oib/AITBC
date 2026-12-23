"""#5161: the slash obligation is a lifecycle, not a one-shot fire.

The auditor (23 Dec, follow-up to #5101): in four cases the buyer is
refunded, the bond is never slashed, and nothing tries again:

- auto-adjudication stores no obligation at all, so a refund that seals
  after the batch owes a slash nothing ever collects;
- the obligation fires exactly once, in the pass that settles the refund —
  a service stop or a missing setting at that moment loses it forever,
  because the sweep never selects a refunded row again;
- "miner has no wallet" and "computed slash amount is zero" are missing
  from the refusal list, so the obligation is marked fulfilled although
  nothing was slashed.

Direction (auditor): store the obligation in auto-adjudication too, before
the refund; let a sweeper pick up open obligations of refunded payments
until the slash is recorded; close an obligation only when a slash was
submitted, or when no bond exists.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

from test_adjudicate_skips_ruled_5177 import _make_completed_shadow, _make_disputed_job, _run_batch
from test_stuck_escrow_sweeper import _make_job_and_payment

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


@pytest.fixture
def sweep_session(db_engine):
    with Session(db_engine) as session:
        yield session


def _obligation_meta() -> dict:
    return {
        "operator_ruling": {
            "outcome": "refund",
            "reason": "work was wrong",
            "ruled_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
            "ruled_by": "admin-1",
        },
        "slash_obligation": {
            "condition": "fraud",
            "reason": "work was wrong",
            "ruled_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
            "fulfilled_at": None,
        },
        "disputed_at": (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
    }


def _run_sweep(session, slash_result):
    mock_service = MagicMock()
    mock_service.refund_payment = AsyncMock(return_value=False)
    mock_service.release_payment = AsyncMock(return_value=False)
    with (
        patch(f"{_SWEEPER}.PaymentService") as mock_service_cls,
        patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls,
    ):
        mock_service_cls.return_value = mock_service
        mock_slash = MagicMock()
        mock_slash.slash = AsyncMock(return_value=slash_result)
        mock_slash_cls.return_value = mock_slash
        asyncio.run(StuckEscrowSweeper(session_factory=lambda: session).run_once())
        return mock_slash.slash


def _fire_directly(session, payment_id: str, slash_result):
    """Invoke the obligation fire itself, bypassing the sweep scan — the
    close-rule pins must reach the fire even before the scan exists."""
    from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

    payment = session.get(JobPayment, payment_id)
    from coordinator_api.contexts.infrastructure.domain.job import Job

    job = session.get(Job, payment.job_id)
    with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls:
        mock_slash = MagicMock()
        mock_slash.slash = AsyncMock(return_value=slash_result)
        mock_slash_cls.return_value = mock_slash
        sweeper = StuckEscrowSweeper(session_factory=lambda: session)
        asyncio.run(sweeper._fire_slash_obligation(session, job, payment))
        return mock_slash.slash


# ---------------------------------------------------------------- attack pins


@pytest.mark.asyncio
async def test_auto_adjudication_stores_obligation_before_refund(db_engine):
    """Attack 1: the batch's refund stays in flight (refund_payment False) —
    the payment meta must already carry the open slash obligation. Pre-fix
    nothing is stored, so the late-settling refund owes a slash nothing
    ever collects."""
    with Session(db_engine) as session:
        job, payment = _make_disputed_job(session, "job-5161-a1", "pay-5161-a1")
        _make_completed_shadow(session, job)
        refund_mock = AsyncMock(return_value=False)  # admitted, not sealed
        slash_mock = AsyncMock(return_value={"slashed": False, "reason": "x", "pending_id": "p"})
        await _run_batch(session, refund_mock, slash_mock)
        session.expire_all()
        meta = session.get(JobPayment, "pay-5161-a1").meta_data
    obligation = (meta or {}).get("slash_obligation")
    assert isinstance(obligation, dict) and obligation.get("fulfilled_at") is None, (
        f"no open slash obligation stored with the in-flight refund: {meta}"
    )


def test_miner_no_wallet_leaves_obligation_open(sweep_session):
    """Attack 2: 'miner has no wallet' must NOT close the obligation —
    nothing was slashed. Pre-fix it is marked fulfilled."""
    _make_job_and_payment(
        sweep_session, "job-5161-a2", "pay-5161-a2", state="COMPLETED", payment_status="refunded", meta_data=_obligation_meta()
    )
    payment = sweep_session.get(JobPayment, "pay-5161-a2")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _fire_directly(sweep_session, "pay-5161-a2", {"slashed": False, "reason": "miner has no wallet"})
    assert slash.await_count == 1, "harness: the fire itself must run for the close-rule pin to mean anything"
    sweep_session.expire_all()
    obligation = sweep_session.get(JobPayment, "pay-5161-a2").meta_data["slash_obligation"]
    assert obligation.get("fulfilled_at") is None, f"obligation closed although nothing was slashed: {obligation}"


def test_zero_amount_leaves_obligation_open(sweep_session):
    """Attack 3: 'computed slash amount is zero' must not close it either."""
    _make_job_and_payment(
        sweep_session, "job-5161-a3", "pay-5161-a3", state="COMPLETED", payment_status="refunded", meta_data=_obligation_meta()
    )
    payment = sweep_session.get(JobPayment, "pay-5161-a3")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _fire_directly(sweep_session, "pay-5161-a3", {"slashed": False, "reason": "computed slash amount is zero"})
    assert slash.await_count == 1, "harness: the fire itself must run for the close-rule pin to mean anything"
    sweep_session.expire_all()
    obligation = sweep_session.get(JobPayment, "pay-5161-a3").meta_data["slash_obligation"]
    assert obligation.get("fulfilled_at") is None, f"obligation closed although nothing was slashed: {obligation}"


def test_sweep_refires_open_obligation_on_refunded_row(sweep_session):
    """Attack 4: the payment already settled to refunded in a previous pass
    (or the service stopped before the fire) — the sweep must still pick up
    the open obligation and fire it. Pre-fix refunded rows are never
    selected again."""
    _make_job_and_payment(
        sweep_session, "job-5161-a4", "pay-5161-a4", state="COMPLETED", payment_status="refunded", meta_data=_obligation_meta()
    )
    payment = sweep_session.get(JobPayment, "pay-5161-a4")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _run_sweep(
        sweep_session, {"slashed": False, "reason": "slash submitted — awaiting chain confirmation", "pending_id": "pend-1"}
    )
    assert slash.await_count == 1, "the sweep never re-fired the open obligation on the refunded row"
    sweep_session.expire_all()
    obligation = sweep_session.get(JobPayment, "pay-5161-a4").meta_data["slash_obligation"]
    assert obligation.get("fulfilled_at"), "a submitted slash must close the obligation"


# ------------------------------------------------------------------ controls


def test_fulfilled_obligation_is_not_refired(sweep_session):
    """Control: once closed, the sweep leaves the row alone — exactly one
    slash per the audit's done-when."""
    meta = _obligation_meta()
    meta["slash_obligation"]["fulfilled_at"] = datetime.now(UTC).isoformat()
    _make_job_and_payment(
        sweep_session, "job-5161-c1", "pay-5161-c1", state="COMPLETED", payment_status="refunded", meta_data=meta
    )
    payment = sweep_session.get(JobPayment, "pay-5161-c1")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _run_sweep(sweep_session, {"slashed": False, "reason": "x", "pending_id": "p"})
    assert slash.await_count == 0


def test_no_active_bond_closes_moot(sweep_session):
    """Control: no bond exists — nothing can ever be slashed; the obligation
    closes with the moot evidence recorded rather than re-reporting forever."""
    _make_job_and_payment(
        sweep_session, "job-5161-c2", "pay-5161-c2", state="COMPLETED", payment_status="refunded", meta_data=_obligation_meta()
    )
    payment = sweep_session.get(JobPayment, "pay-5161-c2")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _fire_directly(sweep_session, "pay-5161-c2", {"slashed": False, "reason": "no active bond"})
    assert slash.await_count == 1, "harness: the fire itself must run"
    sweep_session.expire_all()
    obligation = sweep_session.get(JobPayment, "pay-5161-c2").meta_data["slash_obligation"]
    assert obligation.get("fulfilled_at"), f"the moot obligation should close: {obligation}"


def test_unconfigured_authority_leaves_open(sweep_session):
    """Control: the pre-existing 'slashing not configured' stays-open
    behavior is unchanged."""
    _make_job_and_payment(
        sweep_session, "job-5161-c3", "pay-5161-c3", state="COMPLETED", payment_status="refunded", meta_data=_obligation_meta()
    )
    payment = sweep_session.get(JobPayment, "pay-5161-c3")
    payment.status = "refunded"
    sweep_session.add(payment)
    sweep_session.commit()
    slash = _fire_directly(sweep_session, "pay-5161-c3", {"slashed": False, "reason": "slashing not configured"})
    assert slash.await_count == 1, "harness: the fire itself must run"
    sweep_session.expire_all()
    obligation = sweep_session.get(JobPayment, "pay-5161-c3").meta_data["slash_obligation"]
    assert obligation.get("fulfilled_at") is None
