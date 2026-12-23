"""Pins for #5102 — a refunded stranded escrow must not stay failed for good.

Two holes in the stranded-escrow sweeper:

1. An admitted-but-unsealed refund answer (#4861 inflight) is logged as an
   ERROR "refund refused" and counted failed — it is a normal waiting state,
   and with 60 s blocks it is the usual first answer.
2. ``_handle_settled_record`` adopts a chain-refunded record only for
   ``settlement_failed`` rows — a plain ``failed`` row whose escrow the chain
   shows refunded stays ``failed`` forever, with no refund hash, even though
   the money already went back to the buyer.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session

from aitbc_shared import JobPayment
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StrandedEscrowRefundSweeper

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


@pytest.fixture
def sweep_session(db_engine) -> Generator[Session]:
    with Session(db_engine) as session:
        yield session


def _make_failed_payment(session: Session, job_id: str, payment_id: str) -> tuple[Job, JobPayment]:
    job = Job(
        id=job_id,
        client_id="client-1",
        state="FAILED",
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=payment_id,
        payment_status="failed",
        requested_at=datetime.now(UTC) - timedelta(seconds=7200),
        expires_at=datetime.now(UTC) - timedelta(seconds=600),
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-1",
        amount=Decimal("0.1"),
        currency="AITBC",
        status="failed",
        payment_method="aitbc_token",
        escrowed_at=None,
        updated_at=datetime.now(UTC) - timedelta(seconds=3600),
        meta_data={"escrow_error_kind": "unavailable"},
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


def _locked_record(job_id: str, **overrides) -> dict:
    record = {
        "job_id": job_id,
        "contract_id": "0xcontract",
        "state": "funded",
        "status": "locked",
        "buyer": "0xbuyer",
        "provider": "0xprovider",
        "amount": "0.1",
        "released_amount": "0",
        "refunded_amount": "0",
        "created_at": "2026-01-01T00:00:00+00:00",
        "released_at": None,
        "refunded_at": None,
        "release_tx_hash": None,
        "refund_tx_hash": None,
        "lock_tx_hash": "0xlockhash",
    }
    record.update(overrides)
    return record


def _chain_client(record=None, post_result=None) -> MagicMock:
    client = MagicMock()
    client.get = AsyncMock(return_value=record)
    client.post = AsyncMock(return_value=post_result)
    return client


def _run(sweeper: StrandedEscrowRefundSweeper, client: MagicMock):
    with patch(f"{_SWEEPER}.AsyncAITBCHTTPClient", return_value=client):
        return asyncio.run(sweeper.run_once())


@pytest.mark.unit
class TestStrandedRefundRecord5102:
    def test_inflight_answer_is_waiting_not_error(self, sweep_session, caplog):
        """ATTACK: an inflight refund answer must not be counted failed nor logged as ERROR.

        The envelope was admitted exactly once; the next pass's chain read
        adopts the seal. Counting it failed and logging ERROR 'refund
        refused' misreports a normal wait as a refusal.
        """
        _make_failed_payment(sweep_session, "job-inf-1", "pay-inf-1")
        client = _chain_client(
            record=_locked_record("job-inf-1"),
            post_result={"success": False, "inflight": True, "refund_tx_hash": "0xinflight"},
        )
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        with caplog.at_level(logging.ERROR, logger="coordinator_api.contexts.payments.services.stuck_escrow_sweeper"):
            counts = _run(sweeper, client)

        assert counts["failed"] == 0, "an inflight answer is not a failure"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
            f"inflight must not log ERROR: {[r.message for r in caplog.records if r.levelno >= logging.ERROR]}"
        )
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-inf-1")
        assert payment.status == "failed", "nothing is marked while the leg is in flight"

    def test_chain_refunded_record_adopted_for_failed_row(self, sweep_session):
        """ATTACK: a failed row whose escrow the chain shows refunded is adopted with the hash.

        The money already went back to the buyer — the row staying 'failed'
        with no hash misrecords reality and hides the refund from every
        downstream read.
        """
        _make_failed_payment(sweep_session, "job-adop-1", "pay-adop-1")
        record = _locked_record(
            "job-adop-1",
            state="refunded",
            refunded_at="2026-01-02T00:00:00+00:00",
            refund_tx_hash="0xchainrefund",
        )
        client = _chain_client(record=record)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        client.post.assert_not_awaited()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-adop-1")
        assert payment.status == "refunded", f"chain truth not adopted: {payment.status}"
        assert payment.refund_transaction_hash == "0xchainrefund"
        assert payment.refunded_at is not None
        job = sweep_session.get(Job, "job-adop-1")
        assert job.payment_status == "refunded"
        assert counts["refunded"] == 1

    def test_chain_released_record_stays_untouched(self, sweep_session):
        """CONTROL: a chain record showing released (provider paid) is never adopted as a refund."""
        _make_failed_payment(sweep_session, "job-rel-1", "pay-rel-1")
        record = _locked_record("job-rel-1", state="released", released_at="2026-01-02T00:00:00+00:00")
        client = _chain_client(record=record)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        _run(sweeper, client)

        client.post.assert_not_awaited()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-rel-1")
        assert payment.status == "failed"

    def test_absent_record_stays_untouched(self, sweep_session):
        """CONTROL: no escrow on chain — nothing to adopt, no POST."""
        _make_failed_payment(sweep_session, "job-abs-1", "pay-abs-1")
        client = _chain_client(record=None)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        _run(sweeper, client)

        client.post.assert_not_awaited()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-abs-1")
        assert payment.status == "failed"

    def test_synchronous_success_still_marks(self, sweep_session):
        """CONTROL: a refund sealing inside the call still marks refunded with the hash."""
        _make_failed_payment(sweep_session, "job-sync-1", "pay-sync-1")
        client = _chain_client(
            record=_locked_record("job-sync-1"),
            post_result={"success": True, "refund_tx_hash": "0xsynctx"},
        )
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["refunded"] == 1
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-sync-1")
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xsynctx"
