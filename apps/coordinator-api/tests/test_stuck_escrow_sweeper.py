"""Tests for the stuck-escrow auto-refund sweeper."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlmodel import Session, select

from aitbc.exceptions import NetworkError
from aitbc_shared import JobPayment, PaymentEscrow
from coordinator_api.config import settings
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.acceptance import DISPUTED
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import (
    LOCK_ABSENT,
    LOCK_IN_MEMPOOL,
    LOCK_SEALED,
    META_REFUND_SKIPPED,
    META_SETTLEMENT_UNDERFUNDED_AT,
    META_UNSEALED_SINCE,
    REFUND_SKIPPED_NEVER_SEALED,
    StuckEscrowSweeper,
    stuck_escrow_sweeper_enabled,
)

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


@pytest.fixture
def sweep_session(db_engine) -> Generator[Session]:
    with Session(db_engine) as session:
        yield session


def _make_job_and_payment(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    state: str = "CANCELED",
    payment_status: str = "escrowed",
    updated_at: datetime | None = None,
    meta_data: dict | None = None,
    window_seconds: int = 0,
) -> tuple[Job, JobPayment]:
    """Create a job/payment/escrow row for stuck-escrow tests."""
    client_id = "client-1"
    if updated_at is None:
        updated_at = datetime.now(UTC) - timedelta(seconds=300)

    job = Job(
        id=job_id,
        client_id=client_id,
        state=state,
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=payment_id,
        payment_status=payment_status,
        requested_at=datetime.now(UTC) - timedelta(seconds=600),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    if meta_data and window_seconds > 0:
        opened_at = updated_at
        meta_data = dict(meta_data)
        meta_data["acceptance_opened_at"] = opened_at.isoformat()
        meta_data["acceptance_deadline"] = (opened_at + timedelta(seconds=window_seconds)).isoformat()

    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=client_id,
        amount=Decimal("0.001"),
        currency="AITBC",
        status=payment_status,
        payment_method="aitbc_token",
        escrow_address="escrow_abc123",
        escrowed_at=updated_at,
        updated_at=updated_at,
        meta_data=meta_data or {},
    )
    escrow = PaymentEscrow(
        payment_id=payment_id,
        amount=Decimal("0.001"),
        currency="AITBC",
        address="escrow_address_for_payment",
        is_active=True,
        is_released=False,
        is_refunded=False,
    )
    session.add(job)
    session.add(payment)
    session.add(escrow)
    session.commit()
    return job, payment


def _mark_refunded(session: Session, payment_id: str, tx_hash: str | None) -> None:
    """Record a refund on the payment row (sync Session, called from the async fakes)."""
    payment = session.get(JobPayment, payment_id)
    if payment:
        payment.status = "refunded"
        payment.refund_transaction_hash = tx_hash
        payment.refunded_at = datetime.now(UTC)
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        session.commit()


def _fake_refund_with_hash(session: Session, tx_hash: str = "0xdeadbeef") -> AsyncMock:
    """Return an async callable that simulates a real, on-chain refund."""

    async def _refund(client_id: str, job_id: str, payment_id: str, reason: str, *, is_admin: bool = False) -> bool:
        _mark_refunded(session, payment_id, tx_hash)
        return True

    return AsyncMock(side_effect=_refund)


@pytest.mark.unit
class TestStuckEscrowSweeper:
    """StuckEscrowSweeper refunds held escrows for terminal job states."""

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_refunds_canceled_job(self, mock_service_cls, sweep_session):
        """A canceled job with an escrowed payment is refunded."""
        _make_job_and_payment(sweep_session, "job-cancel-1", "pay-cancel-1", state="CANCELED")

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1
        assert counts["failed"] == 0
        mock_service.refund_payment.assert_called_once()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_pages_past_ineligible_head_rows(self, mock_service_cls, sweep_session):
        """#2699: batch_size ineligible rows ahead of an eligible one must not
        starve it — the sweeper pages until a short page."""
        recent = datetime.now(UTC)
        old = datetime.now(UTC) - timedelta(seconds=7200)
        for i in range(3):
            _make_job_and_payment(
                sweep_session,
                f"job-a-inel-{i}",
                f"pay-a-inel-{i}",
                state="CANCELED",
                updated_at=recent,
            )
        _make_job_and_payment(sweep_session, "job-z-eligible", "pay-z-eligible", state="CANCELED", updated_at=old)

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(batch_size=2, session_factory=lambda: sweep_session).run_once())

        assert counts["refunded"] == 1
        mock_service.refund_payment.assert_called_once()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_refunds_failed_job(self, mock_service_cls, sweep_session):
        """A failed job with an escrowed payment is refunded."""
        _make_job_and_payment(sweep_session, "job-fail-1", "pay-fail-1", state="FAILED")

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_refunds_expired_job(self, mock_service_cls, sweep_session):
        """An expired job with an escrowed payment is refunded."""
        _make_job_and_payment(sweep_session, "job-expire-1", "pay-expire-1", state="EXPIRED")

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_refunds_disputed_job(self, mock_service_cls, sweep_session):
        """A disputed payment older than the dispute grace period is refunded."""
        disputed_at = datetime.now(UTC) - timedelta(seconds=90000)
        _make_job_and_payment(
            sweep_session,
            "job-dispute-1",
            "pay-dispute-1",
            state="COMPLETED",
            payment_status=DISPUTED,
            meta_data={"disputed_at": disputed_at.isoformat()},
        )

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_skips_recent_dispute(self, mock_service_cls, sweep_session):
        """A recent dispute is not refunded before the operator can rule."""
        disputed_at = datetime.now(UTC) - timedelta(seconds=60)
        _make_job_and_payment(
            sweep_session,
            "job-dispute-2",
            "pay-dispute-2",
            state="COMPLETED",
            payment_status=DISPUTED,
            meta_data={"disputed_at": disputed_at.isoformat()},
        )

        mock_service = MagicMock()
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 0
        mock_service.refund_payment.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_skips_recent_cancel(self, mock_service_cls, sweep_session):
        """A recently canceled job is not refunded until the min-age passes."""
        _make_job_and_payment(
            sweep_session,
            "job-cancel-2",
            "pay-cancel-2",
            state="CANCELED",
            updated_at=datetime.now(UTC) - timedelta(seconds=10),
        )

        mock_service = MagicMock()
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(
            StuckEscrowSweeper(
                session_factory=lambda: sweep_session,
                min_age_seconds=120,
            ).run_once()
        )

        assert counts["candidates"] == 0
        mock_service.refund_payment.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_skips_released_payments(self, mock_service_cls, sweep_session):
        """A canceled job whose payment is already released is not a candidate."""
        _make_job_and_payment(sweep_session, "job-cancel-3", "pay-cancel-3", state="CANCELED", payment_status="released")

        mock_service = MagicMock()
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 0
        mock_service.refund_payment.assert_not_called()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_sweeper_downgrades_unbacked_refund_without_hash(self, mock_service_cls, sweep_session):
        """A refund with no on-chain hash is downgraded to failed."""
        _make_job_and_payment(sweep_session, "job-unbacked-1", "pay-unbacked-1", state="CANCELED")

        async def _fake_unbacked_refund(
            client_id: str, job_id: str, payment_id: str, reason: str, *, is_admin: bool = False
        ) -> bool:
            _mark_refunded(sweep_session, payment_id, None)
            return True

        mock_service = MagicMock()
        mock_service.refund_payment = AsyncMock(side_effect=_fake_unbacked_refund)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 0
        assert counts["failed"] == 1
        payment = sweep_session.get(JobPayment, "pay-unbacked-1")
        assert payment.status == "failed"
        assert payment.refund_transaction_hash is None

    def test_stuck_escrow_sweeper_enabled_default(self):
        """The stuck-escrow sweeper is enabled by default."""
        old = os.environ.pop("COORDINATOR_STUCK_ESCROW_SWEEP_ENABLED", None)
        try:
            assert stuck_escrow_sweeper_enabled() is True
        finally:
            if old is not None:
                os.environ["COORDINATOR_STUCK_ESCROW_SWEEP_ENABLED"] = old


def _rpc_refusal(status_code: int) -> NetworkError:
    """A NetworkError chained to the node's HTTP refusal, as AsyncAITBCHTTPClient raises it."""
    request = httpx.Request("POST", "http://rpc.test/rpc/escrow/job/refund")
    response = httpx.Response(
        status_code,
        request=request,
        json={"detail": "escrow lock for job_id=job is not yet sealed in a block (absent or still in mempool)"},
    )
    error = NetworkError(f"HTTP {status_code}")
    error.__cause__ = httpx.HTTPStatusError(f"HTTP {status_code}", request=request, response=response)
    return error


def _refund_raising(error: Exception) -> MagicMock:
    service = MagicMock()
    service.refund_payment = AsyncMock(side_effect=error)
    return service


def _unsealed_meta(seconds_ago: int) -> dict:
    return {META_UNSEALED_SINCE: (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()}


@pytest.mark.unit
class TestUnsealedLockGiveUp:
    """A refund deferred by 425 'lock not sealed' is retried only for a bounded time."""

    @patch(f"{_SWEEPER}.PaymentService")
    def test_first_425_stamps_and_keeps_the_payment_held(self, mock_service_cls, sweep_session):
        _make_job_and_payment(sweep_session, "job-425-first", "pay-425-first", state="EXPIRED")
        mock_service_cls.return_value = _refund_raising(_rpc_refusal(425))
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock()) as presence:
            counts = asyncio.run(sweeper.run_once())

        assert counts["deferred"] == 1
        assert counts["failed"] == 0
        assert counts["demoted"] == 0
        presence.assert_not_called()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-425-first")
        assert payment.status == "escrowed"
        assert datetime.fromisoformat(payment.meta_data[META_UNSEALED_SINCE]) <= datetime.now(UTC)
        assert META_REFUND_SKIPPED not in payment.meta_data

    @patch(f"{_SWEEPER}.PaymentService")
    def test_425_inside_the_window_does_not_ask_the_node(self, mock_service_cls, sweep_session):
        _make_job_and_payment(sweep_session, "job-425-wait", "pay-425-wait", state="EXPIRED", meta_data=_unsealed_meta(600))
        mock_service_cls.return_value = _refund_raising(_rpc_refusal(425))
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock()) as presence:
            counts = asyncio.run(sweeper.run_once())

        assert counts["deferred"] == 1
        presence.assert_not_called()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-425-wait").status == "escrowed"

    @patch(f"{_SWEEPER}.PaymentService")
    def test_lock_absent_after_the_window_demotes_once(self, mock_service_cls, sweep_session):
        _make_job_and_payment(sweep_session, "job-425-gone", "pay-425-gone", state="EXPIRED", meta_data=_unsealed_meta(7200))
        service = _refund_raising(_rpc_refusal(425))
        mock_service_cls.return_value = service
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock(return_value=(LOCK_ABSENT, "0xlock"))):
            counts = asyncio.run(sweeper.run_once())
            again = asyncio.run(sweeper.run_once())

        assert counts["demoted"] == 1
        assert counts["failed"] == 0
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-425-gone")
        assert payment.status == "failed"
        assert payment.refund_transaction_hash is None
        assert payment.meta_data[META_REFUND_SKIPPED] == REFUND_SKIPPED_NEVER_SEALED
        assert sweep_session.get(Job, "job-425-gone").payment_status == "failed"
        escrow = sweep_session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-425-gone")).scalars().one()
        assert escrow.is_active is False
        assert escrow.is_refunded is False
        # The demoted payment is no longer a candidate, so the refund is not retried.
        assert again["candidates"] == 0
        service.refund_payment.assert_called_once()

    @pytest.mark.parametrize("presence", [LOCK_IN_MEMPOOL, LOCK_SEALED])
    @patch(f"{_SWEEPER}.PaymentService")
    def test_lock_still_known_to_the_node_is_not_demoted(self, mock_service_cls, presence, sweep_session):
        _make_job_and_payment(sweep_session, "job-425-pend", "pay-425-pend", state="EXPIRED", meta_data=_unsealed_meta(7200))
        mock_service_cls.return_value = _refund_raising(_rpc_refusal(425))
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock(return_value=(presence, None))):
            counts = asyncio.run(sweeper.run_once())

        assert counts["deferred"] == 1
        assert counts["demoted"] == 0
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-425-pend")
        assert payment.status == "escrowed"
        assert META_REFUND_SKIPPED not in payment.meta_data

    @patch(f"{_SWEEPER}.PaymentService")
    def test_unanswered_lock_probe_is_not_demoted(self, mock_service_cls, sweep_session):
        _make_job_and_payment(sweep_session, "job-425-rpc", "pay-425-rpc", state="EXPIRED", meta_data=_unsealed_meta(7200))
        mock_service_cls.return_value = _refund_raising(_rpc_refusal(425))
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        probe = AsyncMock(side_effect=NetworkError("connection refused"))
        with patch.object(StuckEscrowSweeper, "_lock_presence", probe):
            counts = asyncio.run(sweeper.run_once())

        assert counts["deferred"] == 1
        assert counts["demoted"] == 0
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-425-rpc").status == "escrowed"

    @pytest.mark.parametrize("error", [_rpc_refusal(500), _rpc_refusal(409), RuntimeError("boom")])
    @patch(f"{_SWEEPER}.PaymentService")
    def test_other_refund_errors_behave_as_before(self, mock_service_cls, error, sweep_session):
        _make_job_and_payment(sweep_session, "job-err", "pay-err", state="EXPIRED", meta_data=_unsealed_meta(7200))
        mock_service_cls.return_value = _refund_raising(error)
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock()) as presence:
            counts = asyncio.run(sweeper.run_once())

        assert counts["failed"] == 1
        assert counts["deferred"] == 0
        presence.assert_not_called()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-err")
        assert payment.status == "escrowed"
        assert META_REFUND_SKIPPED not in payment.meta_data

    def test_demotion_leaves_a_payment_another_worker_already_settled(self, sweep_session):
        """The second of two concurrent sweepers changes nothing."""
        job, _payment = _make_job_and_payment(sweep_session, "job-race", "pay-race", state="EXPIRED")
        # The other worker settled the payment after this one selected it.
        payment = sweep_session.get(JobPayment, "pay-race")
        payment.status = "refunded"
        payment.refund_transaction_hash = "0xrefund"
        sweep_session.add(payment)
        sweep_session.commit()

        demoted = StuckEscrowSweeper(session_factory=lambda: sweep_session)._demote_never_sealed(
            sweep_session, job, "pay-race", {}, datetime.now(UTC)
        )

        assert demoted is False
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-race")
        assert payment.status == "refunded"
        assert META_REFUND_SKIPPED not in (payment.meta_data or {})
        assert sweep_session.get(Job, "job-race").payment_status == "escrowed"
        escrow = sweep_session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-race")).scalars().one()
        assert escrow.is_active is True


def _probe_client(mempool: object, record: object = None) -> MagicMock:
    async def _get_json(url: str) -> object:
        if "/rpc/mempool" in url:
            if isinstance(mempool, Exception):
                raise mempool
            return mempool
        if "/rpc/escrow/" in url:
            return record
        raise AssertionError(f"unexpected GET {url}")

    client = MagicMock()
    client.get_json = AsyncMock(side_effect=_get_json)
    return client


@pytest.mark.unit
class TestLockPresenceProbe:
    """_lock_presence answers sealed / mempool / absent and raises when it cannot tell."""

    def _probe(self, client: MagicMock, sealed_hash: str | None = None) -> tuple[str, str | None]:
        with (
            patch(f"{_SWEEPER}.AsyncAITBCHTTPClient", return_value=client),
            patch(f"{_SWEEPER}._lookup_chain_lock", AsyncMock(return_value=sealed_hash)),
        ):
            return asyncio.run(StuckEscrowSweeper()._lock_presence("job-p"))

    def test_sealed_lock(self):
        assert self._probe(_probe_client({"transactions": []}), sealed_hash="0xsealed")[0] == LOCK_SEALED

    def test_lock_in_mempool(self):
        pending = {"transactions": [{"type": "ESCROW_LOCK", "payload": {"job_id": "job-p"}}], "count": 1}
        assert self._probe(_probe_client(pending))[0] == LOCK_IN_MEMPOOL

    def test_absent_lock_names_the_recorded_hash(self):
        pending = {
            "transactions": [{"type": "TRANSFER", "payload": {"job_id": "other"}}],
            "count": 1,
            "raw_window_size": 1,
            "raw_window_truncated": False,
        }
        assert self._probe(_probe_client(pending, {"lock_tx_hash": "0xlock"})) == (LOCK_ABSENT, "0xlock")

    def test_absent_lock_without_an_escrow_record(self):
        client = MagicMock()

        async def _get_json(url: str) -> object:
            if "/rpc/escrow/" in url:
                raise NetworkError("HTTP 404")
            return {"transactions": [], "count": 0, "raw_window_size": 0, "raw_window_truncated": False}

        client.get_json = AsyncMock(side_effect=_get_json)
        assert self._probe(client) == (LOCK_ABSENT, None)

    @pytest.mark.parametrize(
        "mempool",
        [
            {"transactions": [], "count": 0, "error": "mempool unavailable"},
            {"success": False, "transactions": [], "count": 0},
            {"count": 0},
            [],
            {"transactions": [{"payload": {}}] * 500, "count": 500},
            NetworkError("timeout"),
        ],
        ids=["error-key", "success-false", "no-list", "not-a-dict", "full-page", "transport"],
    )
    def test_unusable_mempool_answer_raises(self, mempool):
        with pytest.raises((RuntimeError, NetworkError)):
            self._probe(_probe_client(mempool))


@pytest.mark.unit
class TestLockPresenceProbeWindow4445:
    """#4445: the probe asks for the node's real 500-entry cap and can be
    sender-scoped to the buyer — the old limit=1000 made the 'page full'
    guard unreachable, so a lock past the page read as absent."""

    def _probe_urls(self, sender: str | None = None) -> list[str]:
        urls: list[str] = []

        async def _get_json(url: str) -> object:
            urls.append(url)
            if "/rpc/mempool" in url:
                return {"transactions": [], "count": 0, "raw_window_size": 0, "raw_window_truncated": False}
            if "/rpc/escrow/" in url:
                return {"lock_tx_hash": "0xlock"}
            raise AssertionError(f"unexpected GET {url}")

        client = MagicMock()
        client.get_json = AsyncMock(side_effect=_get_json)
        with (
            patch(f"{_SWEEPER}.AsyncAITBCHTTPClient", return_value=client),
            patch(f"{_SWEEPER}._lookup_chain_lock", AsyncMock(return_value=None)),
        ):
            asyncio.run(StuckEscrowSweeper()._lock_presence("job-p", sender=sender))
        return urls

    def test_probe_asks_for_the_node_cap(self):
        mempool_urls = [u for u in self._probe_urls() if "/rpc/mempool" in u]
        assert mempool_urls == [f"{settings.blockchain_rpc_url.rstrip('/')}/rpc/mempool?limit=500"]

    def test_probe_scopes_to_the_buyer_sender(self):
        mempool_urls = [u for u in self._probe_urls(sender="0xBuyer") if "/rpc/mempool" in u]
        assert mempool_urls == [f"{settings.blockchain_rpc_url.rstrip('/')}/rpc/mempool?limit=500&sender=0xBuyer"]

    def test_full_page_without_completeness_metadata_raises(self):
        """#4562: page length is no longer the completeness signal — a full
        page without pre-eviction metadata is simply unclassifiable (the
        node may predate #4553), so absence is unknown either way."""
        pending = {"transactions": [{"payload": {"job_id": "other"}}] * 500, "count": 500}
        with pytest.raises(RuntimeError, match="not proven complete"):
            self._probe_with(_probe_client(pending))

    def test_truncated_raw_window_raises_even_when_post_eviction_page_shrinks(self):
        """#4562 validator regression pin: the node slices to the cap BEFORE
        evicting sealed entries, so a raw window truncated at 500 can answer
        only 499 post-eviction rows — the old len>=cap check never fired and
        a hidden live lock read as absent, feeding demotion with no refund.
        raw_window_truncated=True must mean unknown regardless of page size."""
        pending = {
            "transactions": [{"payload": {"job_id": "other"}}] * 499,
            "count": 499,
            "raw_window_size": 500,
            "raw_window_truncated": True,
        }
        with pytest.raises(RuntimeError, match="not proven complete"):
            self._probe_with(_probe_client(pending))

    def test_full_page_proven_complete_allows_absence(self):
        """#4562: a page AT the cap with raw_window_truncated=False is a
        complete window — the raw source fit the slice. Absence is proven;
        the old length check would have raised wrongly here."""
        pending = {
            "transactions": [{"payload": {"job_id": "other"}}] * 500,
            "count": 500,
            "raw_window_size": 500,
            "raw_window_truncated": False,
        }
        assert self._probe_with(_probe_client(pending, {"lock_tx_hash": "0xlock"})) == (LOCK_ABSENT, "0xlock")

    def test_lock_visible_in_a_truncated_window_is_still_positive_evidence(self):
        """#4562: presence needs no completeness — a live entry visible in
        the page proves itself wherever the window cut off."""
        pending = {
            "transactions": [{"type": "ESCROW_LOCK", "payload": {"job_id": "job-p"}}],
            "count": 1,
            "raw_window_size": 500,
            "raw_window_truncated": True,
        }
        assert self._probe_with(_probe_client(pending))[0] == LOCK_IN_MEMPOOL

    def _probe_with(self, client: MagicMock):
        with (
            patch(f"{_SWEEPER}.AsyncAITBCHTTPClient", return_value=client),
            patch(f"{_SWEEPER}._lookup_chain_lock", AsyncMock(return_value=None)),
        ):
            return asyncio.run(StuckEscrowSweeper()._lock_presence("job-p"))

    @patch(f"{_SWEEPER}.PaymentService")
    def test_buyer_address_from_meta_scopes_the_probe(self, mock_service_cls, sweep_session):
        """The sweeper passes meta_data.buyer_address as the mempool
        sender scope — the page then covers the lock signer, not just the
        mempool head."""
        meta = _unsealed_meta(7200)
        meta["buyer_address"] = "0xBuyer123"
        _make_job_and_payment(sweep_session, "job-425-buyer", "pay-425-buyer", state="EXPIRED", meta_data=meta)
        mock_service_cls.return_value = _refund_raising(_rpc_refusal(425))
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, unsealed_giveup_seconds=3600)

        with patch.object(StuckEscrowSweeper, "_lock_presence", AsyncMock(return_value=(LOCK_ABSENT, "0xlock"))) as presence:
            counts = asyncio.run(sweeper.run_once())

        assert counts["demoted"] == 1
        presence.assert_awaited_once_with("job-425-buyer", sender="0xBuyer123")


def _underfund_refusal() -> HTTPException:
    """The 502 ``refund_payment`` raises when the settlement wallet is short (#2329)."""
    return HTTPException(
        status_code=502,
        detail=(
            "escrow settlement upstream error: insufficient balance for sender "
            "'0x1563915e194dcfbA1943570603f7606a3115508': has 6800000, needs 10100000; "
            "the refund can be retried"
        ),
    )


def _other_upstream_502() -> HTTPException:
    """A 502 without the underfunded signature must keep the generic path."""
    return HTTPException(
        status_code=502,
        detail="escrow settlement upstream error: settlement node timeout; the refund can be retried",
    )


@pytest.mark.unit
class TestSettlementWalletUnderfunded:
    """A 502 'insufficient balance for sender' is tagged, counted and deduped (#2329)."""

    @patch(f"{_SWEEPER}.PaymentService")
    def test_underfunded_refund_warns_once_and_keeps_retrying(self, mock_service_cls, sweep_session, caplog):
        _make_job_and_payment(sweep_session, "job-under-1", "pay-under-1", state="EXPIRED")
        service = _refund_raising(_underfund_refusal())
        mock_service_cls.return_value = service
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session)

        with caplog.at_level(logging.WARNING, logger=_SWEEPER):
            first = asyncio.run(sweeper.run_once())
            second = asyncio.run(sweeper.run_once())

        # Still a failure, still retried every sweep -- a top-up self-heals.
        assert first["failed"] == 1
        assert second["failed"] == 1
        assert service.refund_payment.await_count == 2

        tagged = [r for r in caplog.records if "settlement_wallet_underfunded" in r.getMessage()]
        assert len(tagged) == 1
        assert tagged[0].levelno == logging.WARNING

        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-under-1")
        assert payment.status == "escrowed"
        assert META_SETTLEMENT_UNDERFUNDED_AT in payment.meta_data

    @patch(f"{_SWEEPER}.PaymentService")
    def test_underfunded_warning_fires_again_after_the_window(self, mock_service_cls, sweep_session, caplog):
        stale = (datetime.now(UTC) - timedelta(seconds=7200)).isoformat()
        _make_job_and_payment(
            sweep_session,
            "job-under-2",
            "pay-under-2",
            state="EXPIRED",
            meta_data={META_SETTLEMENT_UNDERFUNDED_AT: stale},
        )
        mock_service_cls.return_value = _refund_raising(_underfund_refusal())
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session, underfund_alert_seconds=3600)

        with caplog.at_level(logging.WARNING, logger=_SWEEPER):
            counts = asyncio.run(sweeper.run_once())

        assert counts["failed"] == 1
        tagged = [r for r in caplog.records if "settlement_wallet_underfunded" in r.getMessage()]
        assert len(tagged) == 1

        sweep_session.expire_all()
        stamp = datetime.fromisoformat(sweep_session.get(JobPayment, "pay-under-2").meta_data[META_SETTLEMENT_UNDERFUNDED_AT])
        assert stamp > datetime.now(UTC) - timedelta(seconds=60)

    @patch(f"{_SWEEPER}.PaymentService")
    def test_other_502_still_logs_the_generic_error_every_sweep(self, mock_service_cls, sweep_session, caplog):
        _make_job_and_payment(sweep_session, "job-under-3", "pay-under-3", state="EXPIRED")
        service = _refund_raising(_other_upstream_502())
        mock_service_cls.return_value = service
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session)

        with caplog.at_level(logging.WARNING, logger=_SWEEPER):
            first = asyncio.run(sweeper.run_once())
            second = asyncio.run(sweeper.run_once())

        assert first["failed"] == 1
        assert second["failed"] == 1
        assert service.refund_payment.await_count == 2
        generic = [r for r in caplog.records if "Stuck escrow sweep raised" in r.getMessage()]
        assert len(generic) == 2
        assert all(r.levelno == logging.ERROR for r in generic)

        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-under-3")
        assert payment.status == "escrowed"
        assert META_SETTLEMENT_UNDERFUNDED_AT not in payment.meta_data

    @patch(f"{_SWEEPER}.PaymentService")
    def test_underfunded_signature_in_the_httpx_chain_is_classified(self, mock_service_cls, sweep_session, caplog):
        """A raw httpx 502 carrying the node's detail classifies the same way."""
        request = httpx.Request("POST", "http://rpc.test/rpc/escrow/job/refund")
        response = httpx.Response(
            502,
            request=request,
            json={"detail": "insufficient balance for sender '0xabc': has 1, needs 2"},
        )
        status_error = httpx.HTTPStatusError("HTTP 502", request=request, response=response)
        error = NetworkError("HTTP 502")
        error.__cause__ = status_error

        _make_job_and_payment(sweep_session, "job-under-4", "pay-under-4", state="EXPIRED")
        mock_service_cls.return_value = _refund_raising(error)
        sweeper = StuckEscrowSweeper(session_factory=lambda: sweep_session)

        with caplog.at_level(logging.WARNING, logger=_SWEEPER):
            counts = asyncio.run(sweeper.run_once())

        assert counts["failed"] == 1
        tagged = [r for r in caplog.records if "settlement_wallet_underfunded" in r.getMessage()]
        assert len(tagged) == 1


@pytest.mark.unit
class TestStuckEscrowDeliveredGate:
    """#2680: delivered output makes the auto-refund an arbiter call.

    The sweeper refunds as admin, which skips the delivered-work gate in
    ``refund_payment`` — a client cancelling a RUNNING job after delivery
    would collect the work AND the refund. The sweeper must leave the
    payment held instead.
    """

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_canceled_job_with_delivered_result_is_not_refunded(self, mock_service_cls, sweep_session):
        job, _payment = _make_job_and_payment(sweep_session, "job-dlv-1", "pay-dlv-1", state="CANCELED")
        job.result = {"output": "the mined answer"}
        sweep_session.add(job)
        sweep_session.commit()

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 0
        mock_service.refund_payment.assert_not_called()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-dlv-1").status == "escrowed"

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_canceled_job_with_failure_result_still_refunds(self, mock_service_cls, sweep_session):
        """A stored failure payload is not delivery (#2244 semantics)."""
        job, _payment = _make_job_and_payment(sweep_session, "job-dlv-2", "pay-dlv-2", state="CANCELED")
        job.result = {"status": "failed", "error": "miner crashed"}
        sweep_session.add(job)
        sweep_session.commit()

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1
        mock_service.refund_payment.assert_called_once()

    @patch("coordinator_api.contexts.payments.services.stuck_escrow_sweeper.PaymentService")
    def test_disputed_job_still_auto_refunds_after_grace(self, mock_service_cls, sweep_session):
        """Scope pin: the delivered gate covers the terminal-state branch
        only. The disputed branch keeps its designed 24h operator-timeout
        auto-refund — a COMPLETED job always reads as delivered, so gating
        it would strand every unresolved dispute."""
        job, _payment = _make_job_and_payment(
            sweep_session,
            "job-dlv-3",
            "pay-dlv-3",
            state="COMPLETED",
            payment_status=DISPUTED,
            meta_data={"disputed_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat()},
        )
        job.result = {"output": "delivered before the dispute"}
        sweep_session.add(job)
        sweep_session.commit()

        mock_service = MagicMock()
        mock_service.refund_payment = _fake_refund_with_hash(sweep_session)
        mock_service_cls.return_value = mock_service

        counts = asyncio.run(StuckEscrowSweeper(session_factory=lambda: sweep_session).run_once())

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1
        mock_service.refund_payment.assert_called_once()
