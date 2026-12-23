"""Pins for #5135 — the settlement reconciler releases a completed job whose
acceptance window never opened.

The auditor's repro (#5082 follow-up): acceptance window configured, job
completed, window never opened, payment ``escrowed`` → the reconciler calls
``release_payment`` directly and the buyer's rejection right is gone minutes
after completion. The #5082 fix covered only rows already ``pending_acceptance``;
the reconciler's candidate set is exactly the rows that never got there.

Done when: with the window switched on and no window evidence on the row, the
reconciler opens the window instead of releasing — the same pause every other
customer gets — and the acceptance sweeper owns the row from there.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from coordinator_api.contexts.payments.services.settlement_reconciler import (
    SettlementReconciler,
)


@contextmanager
def _fake_session(jobs, payments=None):
    session = MagicMock()
    session.execute.return_value.scalars.return_value.all.return_value = jobs
    payments = payments or {}
    session.get.side_effect = lambda model, pk: payments.get(pk)
    yield session


def _factory(jobs, payments=None):
    return lambda: _fake_session(jobs, payments)


def _job(job_id="job-1", payment_id="pay-1"):
    return SimpleNamespace(
        id=job_id,
        client_id="client-1",
        payment_id=payment_id,
        payment_status="escrowed",
        constraints=None,
    )


def _payment(payment_id="pay-1", meta=None):
    return SimpleNamespace(id=payment_id, status="escrowed", meta_data=meta or {}, updated_at=None)


@pytest.mark.asyncio
async def test_window_on_no_window_evidence_opens_instead_of_releasing(monkeypatch):
    """The auditor's exact repro: window configured, none ever opened — the
    reconciler must not release; it opens the window and hands the row to the
    acceptance sweeper."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "3600")
    job = _job()
    payment = _payment(meta={})
    reconciler = SettlementReconciler(session_factory=_factory([job], {"pay-1": payment}))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        counts = await reconciler.run_once()

    svc.return_value.release_payment.assert_not_called()
    assert payment.status == "pending_acceptance"
    assert payment.meta_data.get("acceptance_deadline"), "an opened window must carry its deadline"
    assert counts.get("opened") == 1
    assert counts["settled"] == 0


@pytest.mark.asyncio
async def test_window_on_row_with_deadline_is_held_not_released(monkeypatch):
    """A row that carries window evidence but sat in the wrong status keeps the
    buyer's remaining time: no release, and the original deadline is preserved
    rather than restarted."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "3600")
    job = _job()
    payment = _payment(
        meta={"acceptance_deadline": "2999-01-01T00:00:00+00:00", "acceptance_opened_at": "2999-01-01T00:00:00+00:00"}
    )
    reconciler = SettlementReconciler(session_factory=_factory([job], {"pay-1": payment}))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        await reconciler.run_once()

    svc.return_value.release_payment.assert_not_called()
    assert payment.status == "pending_acceptance"
    assert payment.meta_data["acceptance_deadline"] == "2999-01-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_window_off_releases_as_before(monkeypatch):
    """Control: with no acceptance window configured the reconciler's release
    retry is byte-for-byte the legacy behavior."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "0")
    job = _job()
    payment = _payment(meta={})
    reconciler = SettlementReconciler(session_factory=_factory([job], {"pay-1": payment}))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        counts = await reconciler.run_once()

    assert counts["settled"] == 1
    assert counts.get("opened", 0) == 0
    assert payment.status == "escrowed"


@pytest.mark.asyncio
async def test_opened_window_uses_the_job_constraint_override(monkeypatch):
    """The opened window honors the buyer's own constraint override, clamped —
    same semantics as the completion path."""
    monkeypatch.setenv("COORDINATOR_ACCEPTANCE_WINDOW_SECONDS", "3600")
    job = _job()
    job.constraints = {"acceptance_window_seconds": 60}
    payment = _payment(meta={})
    reconciler = SettlementReconciler(session_factory=_factory([job], {"pay-1": payment}))

    with patch("coordinator_api.contexts.payments.services.payments.PaymentService") as svc:
        svc.return_value.release_payment = AsyncMock(return_value=True)
        await reconciler.run_once()

    from coordinator_api.contexts.payments.acceptance import deadline_from

    deadline = deadline_from(payment.meta_data)
    assert deadline is not None
    # 60s override, not the 3600s default: the deadline lands within minutes, not hours.
    from datetime import UTC, datetime

    assert (deadline - datetime.now(UTC)).total_seconds() < 600
