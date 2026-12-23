"""#5101: a dispute won by the buyer slashes the bond when the refund settles.

The synchronous resolve path slashed only when the refund settled inside the
ruling call itself. A refund admitted-but-unsealed answered 502, the ruling
was re-issuable — and when the envelope later sealed (through the sweeper's
re-drive), no slash ever fired: slashing existed only in the synchronous
path. Hence the audit: the bond burns only when the operator rules twice.

The slash obligation is now stored with the ruling and discharged by the
sweeper when the ruled refund confirms — the slash follows the settlement,
not the synchronous call shape.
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


def _obligation_meta(*, fulfilled: bool = False) -> dict:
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
            "fulfilled_at": datetime.now(UTC).isoformat() if fulfilled else None,
        },
        "disputed_at": (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
    }


def _slash_mock() -> AsyncMock:
    return AsyncMock(return_value={"slashed": True, "tx_hash": "0xslash"})


@pytest.mark.unit
class TestSlashObligation:
    @patch(f"{_SWEEPER}.PaymentService")
    def test_confirmed_ruled_refund_fires_the_slash(self, mock_service_cls, sweep_session):
        """The audit's attack: obligation + confirmed refund ⇒ slash fires."""
        _make_job_and_payment(
            sweep_session, "job-so-1", "pay-so-1", state="COMPLETED", payment_status="disputed", meta_data=_obligation_meta()
        )

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls:
            mock_slash = MagicMock()
            mock_slash.slash = _slash_mock()
            mock_slash_cls.return_value = mock_slash
            asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_slash.slash.assert_called_once()
        payment = sweep_session.get(JobPayment, "pay-so-1")
        assert payment.meta_data["slash_obligation"]["fulfilled_at"]

    @patch(f"{_SWEEPER}.PaymentService")
    def test_no_obligation_no_slash(self, mock_service_cls, sweep_session):
        """An unruled timeout refund slashes nothing — no operator judged."""
        meta = {"disputed_at": (datetime.now(UTC) - timedelta(hours=30)).isoformat()}
        _make_job_and_payment(
            sweep_session, "job-so-2", "pay-so-2", state="COMPLETED", payment_status="disputed", meta_data=meta
        )

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls:
            mock_slash = MagicMock()
            mock_slash.slash = _slash_mock()
            mock_slash_cls.return_value = mock_slash
            asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_slash.slash.assert_not_called()

    @patch(f"{_SWEEPER}.PaymentService")
    def test_fulfilled_obligation_does_not_refire(self, mock_service_cls, sweep_session):
        """A discharged obligation is audit evidence, not a second trigger."""
        _make_job_and_payment(
            sweep_session,
            "job-so-3",
            "pay-so-3",
            state="COMPLETED",
            payment_status="disputed",
            meta_data=_obligation_meta(fulfilled=True),
        )

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls:
            mock_slash = MagicMock()
            mock_slash.slash = _slash_mock()
            mock_slash_cls.return_value = mock_slash
            asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_slash.slash.assert_not_called()

    @patch(f"{_SWEEPER}.PaymentService")
    def test_unconfirmed_refund_fires_nothing(self, mock_service_cls, sweep_session):
        """The refund failing keeps the obligation pending — no settlement,
        no slash (G5/D1 order)."""
        _make_job_and_payment(
            sweep_session, "job-so-4", "pay-so-4", state="COMPLETED", payment_status="disputed", meta_data=_obligation_meta()
        )

        mock_service = MagicMock()
        mock_service.refund_payment = AsyncMock(return_value=False)
        mock_service.release_payment = AsyncMock(return_value=False)
        mock_service_cls.return_value = mock_service

        with patch("coordinator_api.contexts.market.services.bond_slashing.BondSlashingService") as mock_slash_cls:
            mock_slash = MagicMock()
            mock_slash.slash = _slash_mock()
            mock_slash_cls.return_value = mock_slash
            asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        mock_slash.slash.assert_not_called()
        payment = sweep_session.get(JobPayment, "pay-so-4")
        assert not payment.meta_data["slash_obligation"]["fulfilled_at"]
