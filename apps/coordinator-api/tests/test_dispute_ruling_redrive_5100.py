"""#5100: a stored operator ruling decides which side the sweeper pays.

An operator ruling on a disputed payment does not always settle synchronously
— the release or refund leg can be admitted-but-unsealed, and the resolve
endpoint answered 502 with the payment left DISPUTED. Before this fix the
ruling itself was never stored anywhere: when the in-flight envelope then
dropped, nothing re-drove the ruled direction, and 24h after the dispute the
stuck-escrow sweeper auto-refunded the buyer — paying the exact side the
operator ruled AGAINST.

The ruling is now persisted in the payment meta before the settlement drive,
and the sweeper re-drives the ruled direction: a 'release' ruling is
re-released (never refunded), immediately rather than after the dispute
grace — the grace exists to give the operator time to rule, and a recorded
ruling means the ruling is made.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment

from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

from test_stuck_escrow_sweeper import _fake_refund_with_hash, _make_job_and_payment

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


@pytest.fixture
def sweep_session(db_engine):
    with Session(db_engine) as session:
        yield session


def _ruling(outcome: str, age_hours: int = 1) -> dict:
    return {
        "operator_ruling": {
            "outcome": outcome,
            "reason": "operator reviewed",
            "ruled_at": (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat(),
            "ruled_by": "admin-1",
        },
        "disputed_at": (datetime.now(UTC) - timedelta(hours=age_hours + 1)).isoformat(),
    }


def _disputed(session, job_id, payment_id, meta):
    return _make_job_and_payment(
        session,
        job_id,
        payment_id,
        state="COMPLETED",
        payment_status="disputed",
        meta_data=meta,
    )


@pytest.mark.unit
class TestRuledDisputeReDrive:
    @patch(f"{_SWEEPER}.PaymentService")
    def test_release_ruling_is_rereleased_never_refunded(self, mock_service_cls, sweep_session):
        """The audit's attack: ruling 'release' must never sweep to the buyer."""
        _disputed(sweep_session, "job-rr-1", "pay-rr-1", _ruling("release", age_hours=1))

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_service.release_payment.assert_called_once()
        mock_service.refund_payment.assert_not_called()
        payment = sweep_session.get(JobPayment, "pay-rr-1")
        assert payment.status == "disputed"

    @patch(f"{_SWEEPER}.PaymentService")
    def test_release_ruling_is_eligible_before_the_dispute_grace(self, mock_service_cls, sweep_session):
        """A recorded ruling IS the resolution — the 24h grace exists for the
        operator to rule, not for a ruled payment to wait out."""
        _disputed(sweep_session, "job-rr-2", "pay-rr-2", _ruling("release", age_hours=1))

        mock_service = MagicMock()
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        # one hour into a 24h grace — the sweep still picks the row up
        assert counts["candidates"] >= 1
        mock_service.release_payment.assert_called_once()

    @patch(f"{_SWEEPER}.PaymentService")
    def test_unruled_old_dispute_still_refunds(self, mock_service_cls, sweep_session):
        """No ruling: the operator-timeout fallback is unchanged."""
        meta = {"disputed_at": (datetime.now(UTC) - timedelta(hours=30)).isoformat()}
        _disputed(sweep_session, "job-rr-3", "pay-rr-3", meta)

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_service.refund_payment.assert_called_once()
        mock_service.release_payment.assert_not_called()

    @patch(f"{_SWEEPER}.PaymentService")
    def test_refund_ruling_takes_the_refund_path(self, mock_service_cls, sweep_session):
        """A 'refund' ruling re-drives the refund — the ruled and default
        directions agree, so the sweep pays the buyer as before."""
        _disputed(sweep_session, "job-rr-4", "pay-rr-4", _ruling("refund", age_hours=30))

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_service.refund_payment.assert_called_once()
        mock_service.release_payment.assert_not_called()

    @patch(f"{_SWEEPER}.PaymentService")
    def test_unparseable_ruling_pays_neither_side(self, mock_service_cls, sweep_session):
        """A corrupt ruling is evidence, not a verdict: skip the row loudly
        rather than guess which side to pay."""
        meta = _ruling("release", age_hours=30)
        meta["operator_ruling"]["outcome"] = "sideways"
        _disputed(sweep_session, "job-rr-5", "pay-rr-5", meta)

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_service.refund_payment.assert_not_called()
        mock_service.release_payment.assert_not_called()
        payment = sweep_session.get(JobPayment, "pay-rr-5")
        assert payment.status == "disputed"
