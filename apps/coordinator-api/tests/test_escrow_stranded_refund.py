"""Tests for the stranded late-seal escrow refund sweeper (#2996).

A paid ``aitbc ai submit`` whose /v1/payments escrow-create response was lost
can still land the ESCROW_LOCK minutes later: the payment stays ``failed``
while the chain escrow reads locked — buyer funds stranded. The sweeper
point-reads the node's escrow record and refunds only live, unsettled locks.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlmodel import Session, select

from aitbc.exceptions import NetworkError
from aitbc_shared import JobPayment, PaymentEscrow
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.settlement_reconciler import SettlementReconciler
from coordinator_api.contexts.payments.domain.escrow_relay import EscrowRelay
from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import (
    META_ABSENT_LAST_PROBE_AT,
    META_ABSENT_PROBE_COUNT,
    META_ESCROW_LOCK_TX_HASH,
    META_STRANDED_REFUND,
    StrandedEscrowRefundSweeper,
    _absent_backoff_seconds,
    _absent_probe_due,
    _escrow_record_is_refunded,
    _escrow_record_is_stranded,
    _is_unreachable_stranded_refund,
    stranded_escrow_refund_sweeper_enabled,
)

_SWEEPER = "coordinator_api.contexts.payments.services.stuck_escrow_sweeper"


@pytest.fixture
def sweep_session(db_engine) -> Generator[Session]:
    with Session(db_engine) as session:
        yield session


def _make_failed_payment(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    payment_status: str = "failed",
    payment_method: str = "aitbc_token",
    updated_at: datetime | None = None,
    meta_data: dict | None = None,
    with_escrow_row: bool = False,
) -> tuple[Job, JobPayment]:
    """Create a job + payment row in the stranded-refund shape.

    Mirrors the live specimen: the payment was marked ``failed`` when the
    escrow-create response was lost, so ``escrowed_at`` stays NULL and no
    PaymentEscrow row exists unless the test asks for one.
    """
    client_id = "client-1"
    if updated_at is None:
        updated_at = datetime.now(UTC) - timedelta(seconds=3600)

    job = Job(
        id=job_id,
        client_id=client_id,
        state="FAILED",
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=payment_id,
        payment_status=payment_status,
        requested_at=datetime.now(UTC) - timedelta(seconds=7200),
        expires_at=datetime.now(UTC) - timedelta(seconds=600),
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id=client_id,
        amount=Decimal("0.1"),
        currency="AITBC",
        status=payment_status,
        payment_method=payment_method,
        escrowed_at=None,
        updated_at=updated_at,
        meta_data=meta_data or {"escrow_error_kind": "unavailable"},
    )
    session.add(job)
    session.add(payment)
    if with_escrow_row:
        session.add(
            PaymentEscrow(
                payment_id=payment_id,
                amount=Decimal("0.1"),
                currency="AITBC",
                address="",
                is_active=True,
                is_released=False,
                is_refunded=False,
            )
        )
    session.commit()
    return job, payment


def _locked_record(job_id: str, **overrides) -> dict:
    """The node's GET /rpc/escrow/{job_id} answer for a live locked escrow."""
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


def _chain_client(record=None, post_result=None, post_error=None) -> MagicMock:
    """Fake AsyncAITBCHTTPClient: .get serves the escrow record, .post the refund."""
    client = MagicMock()
    client.get = AsyncMock(return_value=record)
    if post_error is not None:
        client.post = AsyncMock(side_effect=post_error)
    else:
        client.post = AsyncMock(
            return_value=post_result if post_result is not None else {"success": True, "refund_tx_hash": "0xrefundtx"}
        )
    return client


def _run(sweeper: StrandedEscrowRefundSweeper, client: MagicMock):
    with patch(f"{_SWEEPER}.AsyncAITBCHTTPClient", return_value=client):
        return asyncio.run(sweeper.run_once())


@pytest.mark.unit
class TestStrandedEscrowRecordPredicate:
    """_escrow_record_is_stranded is the chain-truth gate; pins its edges."""

    def test_locked_record_is_stranded(self):
        assert _escrow_record_is_stranded(_locked_record("job-1")) is True

    @pytest.mark.parametrize(
        "record",
        [
            None,
            {},
            _locked_record("job-1", state="released", released_at="2026-01-02T00:00:00+00:00"),
            _locked_record("job-1", state="refunded", refunded_at="2026-01-02T00:00:00+00:00", refund_tx_hash="0xr"),
            _locked_record("job-1", refund_tx_hash="0xr"),
            _locked_record("job-1", released_amount="0.05"),
            _locked_record("job-1", state="job_completed"),
            _locked_record("job-1", status="released"),
            # Settled-by-timestamp records _escrow_record_is_settled also catches.
            _locked_record("job-1", released_at="2026-01-02T00:00:00+00:00"),
        ],
    )
    def test_non_stranded_records(self, record):
        assert _escrow_record_is_stranded(record) is False


@pytest.mark.unit
class TestStrandedEscrowRefundSweeper:
    """End-to-end sweep behaviour against a fake chain client."""

    def test_refunds_failed_payment_with_locked_chain_escrow(self, sweep_session):
        """failed payment + chain locked → refund POSTed, row marked refunded."""
        _make_failed_payment(sweep_session, "job-strand-1", "pay-strand-1", with_escrow_row=True)
        client = _chain_client(record=_locked_record("job-strand-1"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 1
        assert counts["stranded"] == 1
        assert counts["refunded"] == 1
        assert counts["failed"] == 0
        client.post.assert_awaited_once()
        args, kwargs = client.post.await_args
        assert args[0].endswith("/rpc/escrow/job-strand-1/refund")
        assert kwargs["json"]["reason"]

        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-strand-1")
        assert payment.status == "refunded"
        assert payment.refunded_at is not None
        assert payment.refund_transaction_hash == "0xrefundtx"
        assert payment.meta_data[META_STRANDED_REFUND] is True
        assert payment.meta_data[META_ESCROW_LOCK_TX_HASH] == "0xlockhash"
        job = sweep_session.get(Job, "job-strand-1")
        assert job.payment_status == "refunded"
        escrow = sweep_session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == "pay-strand-1")).scalars().one()
        assert escrow.is_refunded is True
        assert escrow.is_active is False

    @pytest.mark.parametrize(
        "record",
        [
            None,  # no escrow on chain — nothing was ever locked
            _locked_record("job-x", state="released", released_at="2026-01-02T00:00:00+00:00"),
            _locked_record("job-x", state="refunded", refunded_at="2026-01-02T00:00:00+00:00"),
            _locked_record("job-x", released_amount="0.1"),
        ],
    )
    def test_failed_payment_with_settled_or_absent_escrow_is_untouched(self, sweep_session, record):
        """Chain says refunded/released/absent/paid-out → no refund POST, row stays failed."""
        _make_failed_payment(sweep_session, "job-settled", "pay-settled", meta_data={})
        client = _chain_client(record=record)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 1
        assert counts["stranded"] == 0
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-settled").status == "failed"

    def test_payment_younger_than_grace_is_skipped(self, sweep_session):
        """A failure inside the grace window may still be mid-recovery; skip it."""
        _make_failed_payment(
            sweep_session,
            "job-young",
            "pay-young",
            updated_at=datetime.now(UTC) - timedelta(seconds=60),
        )
        client = _chain_client(record=_locked_record("job-young"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 0
        client.get.assert_not_awaited()
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-young").status == "failed"

    @pytest.mark.parametrize("held_status", ["escrowed", "pending_acceptance", "disputed", "settlement_failed"])
    def test_non_failed_payment_with_locked_escrow_is_untouched(self, sweep_session, held_status):
        """Held payments belong to StuckEscrowSweeper; this pass never touches them."""
        _make_failed_payment(sweep_session, f"job-held-{held_status}", f"pay-held-{held_status}", payment_status=held_status)
        client = _chain_client(record=_locked_record(f"job-held-{held_status}"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, f"pay-held-{held_status}").status == held_status

    def test_non_token_payment_is_untouched(self, sweep_session):
        """EVM/other-method failures never reach the AITBC escrow refund path."""
        _make_failed_payment(sweep_session, "job-evm", "pay-evm", payment_method="evm")
        client = _chain_client(record=_locked_record("job-evm"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 0
        client.post.assert_not_awaited()

    def test_second_run_after_refund_posts_nothing(self, sweep_session):
        """Idempotent: once the row is refunded it leaves the candidate set."""
        _make_failed_payment(sweep_session, "job-once", "pay-once")
        client = _chain_client(record=_locked_record("job-once"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        first = _run(sweeper, client)
        second = _run(sweeper, client)

        assert first["refunded"] == 1
        assert second["candidates"] == 0
        assert client.post.await_count == 1

    def test_cas_loser_does_not_double_mark(self, sweep_session):
        """A worker that loses the status CAS reports skipped, not refunded."""
        _make_failed_payment(sweep_session, "job-cas", "pay-cas")
        client = _chain_client(record=_locked_record("job-cas"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        # Simulate the other worker winning between the chain POST and the
        # local write by moving the row first.
        real_mark = sweeper._mark_stranded_refunded

        def _mark_then_race(session, payment, job, tx_hash, record):
            raced = session.get(JobPayment, payment.id)
            raced.status = "released"
            session.add(raced)
            session.commit()
            return real_mark(session, payment, job, tx_hash, record)

        with patch.object(sweeper, "_mark_stranded_refunded", side_effect=_mark_then_race):
            counts = _run(sweeper, client)

        assert counts["refunded"] == 0
        assert counts["skipped"] == 1
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-cas")
        assert payment.status == "released"

    def test_425_deferral_keeps_payment_failed(self, sweep_session):
        """A 'lock not yet sealed' refusal is retried next sweep, never marked."""
        _make_failed_payment(sweep_session, "job-425", "pay-425")
        request = httpx.Request("POST", "http://rpc.test/rpc/escrow/job-425/refund")
        response = httpx.Response(425, request=request, json={"detail": "lock not yet sealed"})
        status_error = httpx.HTTPStatusError("425", request=request, response=response)
        error = NetworkError("HTTP 425")
        error.__cause__ = status_error
        client = _chain_client(record=_locked_record("job-425"), post_error=error)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["deferred"] == 1
        assert counts["refunded"] == 0
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-425").status == "failed"

    def test_refund_post_refusal_keeps_payment_failed(self, sweep_session):
        """success:false from the node is a failure, not a mark."""
        _make_failed_payment(sweep_session, "job-refused", "pay-refused")
        client = _chain_client(record=_locked_record("job-refused"), post_result={"success": False, "message": "no"})
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["failed"] == 1
        assert counts["refunded"] == 0
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-refused").status == "failed"

    def test_chain_read_error_is_counted_failed(self, sweep_session):
        """A transport failure on the point-read must not read as 'no escrow'."""
        _make_failed_payment(sweep_session, "job-rpcerr", "pay-rpcerr")
        client = _chain_client()
        client.get = AsyncMock(side_effect=NetworkError("connection refused"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["failed"] == 1
        assert counts["stranded"] == 0
        client.post.assert_not_awaited()

    def test_meta_data_without_escrow_error_kind_is_still_a_candidate(self, sweep_session):
        """The chain record is the truth — escrow_error_kind is not required."""
        _make_failed_payment(sweep_session, "job-nometa", "pay-nometa", meta_data={})
        client = _chain_client(record=_locked_record("job-nometa"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["refunded"] == 1

    def test_failed_payment_with_live_retry_payment_is_skipped(self, sweep_session):
        """#4210 headline: an older failed payment must not refund the escrow
        a funded retry on the same job_id actually owns."""
        _make_failed_payment(sweep_session, "job-retry", "pay-retry-old")
        retry = JobPayment(
            id="pay-retry-new",
            job_id="job-retry",
            client_id="client-1",
            amount=Decimal("0.1"),
            currency="AITBC",
            status="escrowed",
            payment_method="aitbc_token",
            escrowed_at=datetime.now(UTC) - timedelta(hours=2),
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        sweep_session.add(retry)
        sweep_session.commit()

        client = _chain_client(record=_locked_record("job-retry"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        assert counts["stranded"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-retry-old").status == "failed"
        assert sweep_session.get(JobPayment, "pay-retry-new").status == "escrowed"

    @pytest.mark.parametrize(
        "live_status", ["pending", "escrowed", "pending_acceptance", "disputed", "settlement_failed", "confirmed"]
    )
    def test_any_live_sibling_status_blocks_the_refund(self, sweep_session, live_status):
        """#4210: the live-payment guard is not limited to escrowed rows —
        any non-terminal sibling may still come to own the lock."""
        _make_failed_payment(sweep_session, "job-live-status", "pay-live-status-old")
        sibling = JobPayment(
            id="pay-live-status-new",
            job_id="job-live-status",
            client_id="client-1",
            amount=Decimal("0.1"),
            currency="AITBC",
            status=live_status,
            payment_method="aitbc_token",
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        sweep_session.add(sibling)
        sweep_session.commit()

        client = _chain_client(record=_locked_record("job-live-status"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()

    @pytest.mark.parametrize("terminal_status", ["refunded", "released", "completed", "skipped"])
    def test_terminal_sibling_does_not_block_the_refund(self, sweep_session, terminal_status):
        """#4210: only LIVE siblings block — a job whose other attempts are
        all terminal still gets its stranded lock refunded. (``failed`` is
        excluded: a failed sibling is itself a stranded candidate.)"""
        _make_failed_payment(sweep_session, "job-terminal", "pay-terminal-old")
        sibling = JobPayment(
            id="pay-terminal-new",
            job_id="job-terminal",
            client_id="client-1",
            amount=Decimal("0.1"),
            currency="AITBC",
            status=terminal_status,
            payment_method="aitbc_token",
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        sweep_session.add(sibling)
        sweep_session.commit()

        client = _chain_client(record=_locked_record("job-terminal"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["refunded"] == 1
        client.post.assert_awaited_once()

    def test_record_lock_hash_mismatch_is_skipped(self, sweep_session):
        """#4210: the payment recorded a different lock hash than the live
        record shows — the escrow belongs to another attempt."""
        _make_failed_payment(
            sweep_session,
            "job-hash",
            "pay-hash",
            meta_data={"escrow_lock_tx_hash": "0xour-lock"},
        )
        client = _chain_client(record=_locked_record("job-hash", lock_tx_hash="0xother-lock"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()

    def test_record_buyer_mismatch_is_skipped(self, sweep_session):
        """#4210: the escrow record names a different buyer than this
        payment's recorded buyer_address."""
        _make_failed_payment(
            sweep_session,
            "job-buyer",
            "pay-buyer",
            meta_data={"buyer_address": "0xBuyerA"},
        )
        client = _chain_client(record=_locked_record("job-buyer", buyer="0xbuyerB"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()

    def test_record_amount_mismatch_is_skipped(self, sweep_session):
        """#4210: the escrow record locked a different amount than this
        payment's charge."""
        _make_failed_payment(sweep_session, "job-amount", "pay-amount", meta_data={})
        client = _chain_client(record=_locked_record("job-amount", amount="0.2"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()

    def test_record_matching_payment_fields_still_refunds(self, sweep_session):
        """#4210: recorded lock hash, buyer and amount all match the attempt —
        the lock is provably this payment's own stranded escrow."""
        _make_failed_payment(
            sweep_session,
            "job-own",
            "pay-own",
            meta_data={
                "escrow_lock_tx_hash": "0xlockhash",
                "buyer_address": "0xBuyer",
            },
        )
        client = _chain_client(record=_locked_record("job-own", buyer="0xbuyer"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["refunded"] == 1
        client.post.assert_awaited_once()

    def test_enabled_by_default(self):
        old = os.environ.pop("COORDINATOR_STRANDED_ESCROW_SWEEP_ENABLED", None)
        try:
            assert stranded_escrow_refund_sweeper_enabled() is True
        finally:
            if old is not None:
                os.environ["COORDINATOR_STRANDED_ESCROW_SWEEP_ENABLED"] = old


# --- #3031: stranded recovery must survive a dead refund ---------------------
#
# A recovered-then-failed refund lands in ``settlement_failed`` via the
# refund-hash audit, but the ordinary and ZK refund queues join
# ``Job.payment_id`` and require ``escrowed_at`` — neither of which a late-lock
# recovery ever established. The stranded sweeper owns the re-pick, keyed by
# ``job_id`` like the chain escrow itself.


def _settlement_failed_stranded_payment(
    session: Session,
    job_id: str,
    payment_id: str,
    *,
    escrowed_at=None,
    job_payment_id=None,
    payment_method: str = "aitbc_token",
    with_flag: bool = True,
    age: timedelta = timedelta(hours=1),
) -> tuple[Job, JobPayment]:
    """The post-requeue shape: settlement_failed + stranded mark, no escrowed_at."""
    meta = {"escrow_error_kind": "unavailable"}
    if with_flag:
        meta[META_STRANDED_REFUND] = True
        meta["refund_hash_rejected"] = {"hash": "0xdeadrefund", "at": datetime.now(UTC).isoformat()}
    job = Job(
        id=job_id,
        client_id="client-1",
        state="FAILED",
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=payment_id if job_payment_id is None else job_payment_id,
        payment_status="settlement_failed",
        requested_at=datetime.now(UTC) - timedelta(hours=2),
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-1",
        amount=Decimal("0.1"),
        currency="AITBC",
        status="settlement_failed",
        payment_method=payment_method,
        escrowed_at=escrowed_at,
        updated_at=datetime.now(UTC) - age,
        meta_data=meta,
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


@pytest.mark.unit
class TestUnreachableStrandedRefundPredicate:
    """_is_unreachable_stranded_refund decides which queue owns a requeued row."""

    def test_flagged_row_without_linkage_is_unreachable(self, sweep_session):
        job, payment = _settlement_failed_stranded_payment(sweep_session, "job-u1", "pay-u1")
        assert _is_unreachable_stranded_refund(payment, job) is True

    def test_flagged_row_displaced_from_job_attachment_is_unreachable(self, sweep_session):
        job, payment = _settlement_failed_stranded_payment(sweep_session, "job-u2", "pay-u2", job_payment_id="pay-other")
        assert _is_unreachable_stranded_refund(payment, job) is True

    def test_fully_linked_row_stays_with_the_standard_queues(self, sweep_session):
        """escrowed_at + job.payment_id means the stuck/ZK queues can see it."""
        job, payment = _settlement_failed_stranded_payment(
            sweep_session, "job-u3", "pay-u3", escrowed_at=datetime.now(UTC) - timedelta(hours=2)
        )
        assert _is_unreachable_stranded_refund(payment, job) is False

    def test_unflagged_settlement_failed_row_is_not_a_stranded_recovery(self, sweep_session):
        job, payment = _settlement_failed_stranded_payment(sweep_session, "job-u4", "pay-u4", with_flag=False)
        assert _is_unreachable_stranded_refund(payment, job) is False

    def test_escrow_record_refunded_predicate(self):
        assert _escrow_record_is_refunded(_locked_record("j", state="refunded", refunded_at="2026-01-02T00:00:00+00:00"))
        assert _escrow_record_is_refunded(_locked_record("j", refund_tx_hash="0xr"))
        assert _escrow_record_is_refunded(_locked_record("j", status="refunded"))
        assert not _escrow_record_is_refunded(_locked_record("j"))
        assert not _escrow_record_is_refunded(None)


@pytest.mark.unit
class TestStrandedRefundRequeueLifecycle:
    """#3031 headline: recovered refund dies -> settlement_failed -> re-picked once."""

    def _requeue_via_audit(self, db_engine, payment_id: str) -> None:
        """Drive the real refund-hash audit against a fake chain: the recorded
        refund hash is apply-rejected and no ESCROW_REFUND sealed, so the row
        must land in settlement_failed."""
        reconciler = SettlementReconciler(min_age_seconds=0, session_factory=lambda: Session(db_engine))

        class _Resp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None):
                if "/rpc/transaction/" in url:
                    return _Resp(200, {"status": "rejected", "block_height": None})
                return _Resp(200, [])

        with (
            patch(
                "coordinator_api.contexts.payments.services.payments.settings",
                new=SimpleNamespace(blockchain_rpc_url="http://rpc.test"),
            ),
            patch(
                "coordinator_api.contexts.payments.services.settlement_reconciler.httpx.AsyncClient",
                return_value=_Client(),
            ),
        ):
            counts = asyncio.run(reconciler._audit_refund_hashes())
        assert counts["refund_requeued"] == 1
        assert payment_id  # row identity used by callers' assertions

    def test_dead_refund_is_repicked_by_the_stranded_sweeper_exactly_once(self, db_engine, sweep_session):
        """Full lifecycle: failed -> stranded refund -> refund dies ->
        settlement_failed -> fresh stranded session re-refunds, once."""
        job, payment = _make_failed_payment(sweep_session, "job-life", "pay-life")
        client = _chain_client(record=_locked_record("job-life"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        first = _run(sweeper, client)
        assert first["refunded"] == 1
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-life")
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrefundtx"
        assert payment.meta_data[META_STRANDED_REFUND] is True

        # While the refund is only submitted (hash recorded, seal unproven)
        # the row is terminally refunded — no queue may re-pick it.
        pending = _run(sweeper, client)
        assert pending["candidates"] == 0
        assert client.post.await_count == 1

        # Age the row past the audit's min-age, then prove the refund died.
        payment.refunded_at = datetime.now(UTC) - timedelta(hours=1)
        payment.updated_at = datetime.now(UTC) - timedelta(hours=1)
        sweep_session.add(payment)
        sweep_session.commit()
        self._requeue_via_audit(db_engine, payment.id)

        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-life")
        assert payment.status == "settlement_failed"
        assert payment.refund_transaction_hash is None
        # The requeue must not have stamped linkage the standard queues need —
        # ownership stays with this sweeper (asserted via the predicate pins).
        assert payment.escrowed_at is None

        # The standard queues still cannot see it: no displacement, no dup path.
        from coordinator_api.contexts.payments.services.stuck_escrow_sweeper import StuckEscrowSweeper

        stuck = StuckEscrowSweeper(session_factory=lambda: sweep_session)
        assert stuck._find_candidates(sweep_session) == []

        # Age past the grace window, then a fresh stranded session: chain
        # still locked -> re-refund exactly once.
        payment.updated_at = datetime.now(UTC) - timedelta(hours=1)
        sweep_session.add(payment)
        sweep_session.commit()
        client2 = _chain_client(
            record=_locked_record("job-life"),
            post_result={"success": True, "refund_tx_hash": "0xrefundtx2"},
        )
        sweeper2 = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)
        second = _run(sweeper2, client2)
        assert second["candidates"] == 1
        assert second["refunded"] == 1
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-life")
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xrefundtx2"

        # And once more: refunded rows leave the candidate set — no duplicates.
        third = _run(sweeper2, client2)
        assert third["candidates"] == 0
        assert client2.post.await_count == 1
        job = sweep_session.get(Job, "job-life")
        assert job.payment_status == "refunded"

    def test_requeued_refund_with_displaced_job_attachment_still_recovers(self, db_engine, sweep_session):
        """job.payment_id points at a newer terminal payment: the stranded
        sweep must refund by job_id without touching the other payment.
        (``completed`` — not ``failed`` — so the sibling is not itself a
        stranded candidate.)"""
        _settlement_failed_stranded_payment(sweep_session, "job-disp", "pay-disp", job_payment_id="pay-newer")
        newer = JobPayment(
            id="pay-newer",
            job_id="job-disp",
            client_id="client-1",
            amount=Decimal("0.1"),
            currency="AITBC",
            status="completed",
            payment_method="aitbc_token",
            escrowed_at=datetime.now(UTC) - timedelta(hours=2),
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        sweep_session.add(newer)
        job = sweep_session.get(Job, "job-disp")
        job.payment_status = "completed"
        sweep_session.add(job)
        sweep_session.commit()

        client = _chain_client(record=_locked_record("job-disp"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)
        counts = _run(sweeper, client)

        assert counts["refunded"] == 1
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-disp").status == "refunded"
        # The newer payment and the job attachment are untouched.
        assert sweep_session.get(JobPayment, "pay-newer").status == "completed"
        job = sweep_session.get(Job, "job-disp")
        assert job.payment_id == "pay-newer"
        assert job.payment_status == "completed"

    def test_requeued_refund_with_live_sibling_payment_is_skipped(self, db_engine, sweep_session):
        """#4210: a live sibling payment may own the job's escrow — the
        stranded sweep must not refund underneath it."""
        _settlement_failed_stranded_payment(sweep_session, "job-live", "pay-live-old", job_payment_id="pay-live-new")
        newer = JobPayment(
            id="pay-live-new",
            job_id="job-live",
            client_id="client-1",
            amount=Decimal("0.1"),
            currency="AITBC",
            status="escrowed",
            payment_method="aitbc_token",
            escrowed_at=datetime.now(UTC) - timedelta(hours=2),
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        sweep_session.add(newer)
        sweep_session.commit()

        client = _chain_client(record=_locked_record("job-live"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)
        counts = _run(sweeper, client)

        assert counts["skipped"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-live-old").status == "settlement_failed"
        assert sweep_session.get(JobPayment, "pay-live-new").status == "escrowed"

    def test_requeued_refund_already_on_chain_is_adopted_not_resubmitted(self, sweep_session):
        """The 'dead' refund sealed after the audit's miss: adopt the chain
        record's hash instead of posting a second refund."""
        _settlement_failed_stranded_payment(sweep_session, "job-adopt", "pay-adopt")
        record = _locked_record(
            "job-adopt",
            state="refunded",
            refunded_at="2026-01-02T00:00:00+00:00",
            refund_tx_hash="0xsealed-late",
        )
        client = _chain_client(record=record)
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["refunded"] == 1
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-adopt")
        assert payment.status == "refunded"
        assert payment.refund_transaction_hash == "0xsealed-late"

    def test_unflagged_settlement_failed_row_is_never_a_candidate(self, sweep_session):
        """A settlement_failed row without the stranded mark belongs to the
        standard queues — this pass must not touch it even when unreachable."""
        _settlement_failed_stranded_payment(sweep_session, "job-plain", "pay-plain", with_flag=False)
        client = _chain_client(record=_locked_record("job-plain"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=0)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-plain").status == "settlement_failed"


@pytest.mark.unit
class TestAbsentProjectionTruthAndBackoff:
    """#4521 respin — the chain-truth + graduated-backoff rework.

    The buyer pre-signs the lock envelope, so every create-failure shape
    leaves a bearer instrument that can seal later through the public
    mempool endpoint regardless of WHY the create was refused. No absence
    proof is ever terminal: rows back their probe interval off toward a
    24h cap but always re-probe, a sealed lock found under an absent
    projection is refunded immediately, and a live relay envelope vetoes
    the backoff entirely.
    """

    @staticmethod
    def _truth_client(record, probe_rows=None, probe_error=None, probe_pages=None) -> MagicMock:
        """URL-routing fake chain client: escrow point-read vs transactions probe.

        ``probe_pages`` (list of row-lists, newest-first) simulates the real
        endpoint's before_id cursor pagination; ``probe_rows`` is the
        single-page shorthand. Pages are served by filtering on the
        before_id query param exactly like the chain does.
        """
        client = MagicMock()
        pages = probe_pages if probe_pages is not None else [probe_rows if probe_rows is not None else []]

        async def _get(url: str):
            if "/rpc/transactions" in url:
                if probe_error is not None:
                    raise probe_error
                before = None
                for part in url.split("&"):
                    if part.startswith("before_id="):
                        before = int(part.split("=", 1)[1])
                pool = [r for page in pages for r in page]
                pool.sort(key=lambda r: r.get("transaction_id", 0), reverse=True)
                if before is not None:
                    pool = [r for r in pool if isinstance(r.get("transaction_id"), int) and r["transaction_id"] < before]
                return pool[:500]
            return record

        async def _get_object_only(url: str):
            """Mirror the real client.get(): object-only, TypeError on arrays."""
            if "/rpc/transactions" in url or "/rpc/mempool" in url or "/rpc/pending" in url:
                raise TypeError(f"{url} returned a JSON array, not an object")
            return record

        client.get = AsyncMock(side_effect=_get_object_only)
        client.get_json = AsyncMock(side_effect=_get)
        client.post = AsyncMock(return_value={"success": True, "refund_tx_hash": "0xrefundtx"})
        return client

    def test_sealed_lock_found_under_absent_projection_is_refunded(self, sweep_session):
        """Req-4 reconcile — the post-submit 425 and different-sealed-lock 409 shapes.

        Both live shapes share the money truth: the create call failed but a
        same-job ESCROW_LOCK sealed anyway, so buyer funds ARE locked for a
        job that never ran. The projection 404 must not read as 'nothing to
        do': the sweeper probes the sealed transaction table directly and
        submits the refund against that chain truth.
        """
        _make_failed_payment(sweep_session, "job-truth-1", "pay-truth-1")
        client = self._truth_client(
            None, probe_rows=[{"transaction_id": 41, "tx_hash": "0xsealedlock", "block_height": 123, "status": "confirmed"}]
        )
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 1
        assert counts["refunded"] == 1
        client.post.assert_awaited_once()
        args, _ = client.post.await_args
        assert args[0].endswith("/rpc/escrow/job-truth-1/refund")
        # The probe must hit the sealed transaction table filtered by job.
        probe_urls = [c.args[0] for c in client.get_json.await_args_list if "/rpc/transactions" in c.args[0]]
        assert probe_urls and "transaction_type=ESCROW_LOCK" in probe_urls[0] and "job_id=job-truth-1" in probe_urls[0]
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-truth-1").status == "refunded"

    @pytest.mark.parametrize("shape", ["nonce_occupancy", "insufficient_balance", "invalid_signature"])
    def test_absent_lock_shapes_stamp_backoff_never_park(self, sweep_session, shape):
        """The dynamic-refusal and static-refusal shapes are treated identically.

        nonce-occupancy and insufficient-balance are state-dependent and can
        become valid; invalid-signature is envelope-terminal TODAY — but the
        buyer-signed envelope is a bearer instrument submittable through the
        public mempool endpoint at any future time, so even it is never
        parked. All three shapes accrue one absence proof and stay failed.
        """
        _make_failed_payment(sweep_session, f"job-{shape}", f"pay-{shape}")
        client = self._truth_client(None, probe_rows=[])
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["absent"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, f"pay-{shape}")
        assert payment.status == "failed"
        assert payment.meta_data[META_ABSENT_PROBE_COUNT] == 1
        assert payment.meta_data[META_ABSENT_LAST_PROBE_AT]

    def test_probe_error_defers_without_stamp(self, sweep_session):
        """A chain-truth probe that errors is 'unknown', never 'absent'.

        Failing closed here is what keeps transport noise from masquerading
        as chain truth — the row stays full-cadence and unstamped.
        """
        _make_failed_payment(sweep_session, "job-perr", "pay-perr")
        client = self._truth_client(None, probe_error=NetworkError("chain rpc unreachable"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["deferred"] == 1
        assert counts["absent"] == 0
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-perr")
        assert payment.status == "failed"
        assert META_ABSENT_PROBE_COUNT not in (payment.meta_data or {})

    def test_relay_envelope_vetoes_backoff(self, sweep_session):
        """A live relay envelope means resubmission is one retry away.

        The coordinator itself can re-drive the buyer-signed lock, so the
        row keeps the full probe cadence — backoff is a noise optimisation,
        never worth delaying the refund a live envelope is owed.
        """
        _make_failed_payment(sweep_session, "job-relay", "pay-relay")
        sweep_session.add(EscrowRelay(client_id="client-1", job_id="job-relay", lock_hash="ab" * 32))
        sweep_session.commit()
        client = self._truth_client(None, probe_rows=[])
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["absent"] == 0
        assert counts["skipped"] == 1
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-relay")
        assert META_ABSENT_PROBE_COUNT not in (payment.meta_data or {})

    def test_stamped_row_inside_interval_is_not_a_candidate(self, sweep_session):
        """The scan filter enforces the backoff: freshly stamped rows skip."""
        _make_failed_payment(
            sweep_session,
            "job-quiet",
            "pay-quiet",
            meta_data={
                META_ABSENT_PROBE_COUNT: 1,
                META_ABSENT_LAST_PROBE_AT: datetime.now(UTC).isoformat(),
            },
        )
        client = self._truth_client(None, probe_rows=[])
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 0
        client.get.assert_not_awaited()

    def test_stamped_row_past_cap_interval_reprobes(self, sweep_session):
        """The never-terminal invariant: even the deepest backoff re-probes.

        A row with 100 consecutive absence proofs sits at the 24h cap; one
        second past the cap it is a candidate again. No stamp, however old
        or however high the count, ever reads as parked — this is the pin
        the money-safety bounce demands: nothing is ever written off.
        """
        _make_failed_payment(
            sweep_session,
            "job-deep",
            "pay-deep",
            meta_data={
                META_ABSENT_PROBE_COUNT: 100,
                META_ABSENT_LAST_PROBE_AT: (datetime.now(UTC) - timedelta(seconds=86401)).isoformat(),
            },
        )
        client = self._truth_client(None, probe_rows=[])
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        counts = _run(sweeper, client)

        assert counts["candidates"] == 1
        assert counts["absent"] == 1
        sweep_session.expire_all()
        assert sweep_session.get(JobPayment, "pay-deep").meta_data[META_ABSENT_PROBE_COUNT] == 101

    def test_settlement_failed_rows_never_back_off(self):
        """settlement_failed rows are active refund recoveries, full cadence always."""
        payment = SimpleNamespace(
            status="settlement_failed",
            meta_data={
                META_ABSENT_PROBE_COUNT: 50,
                META_ABSENT_LAST_PROBE_AT: datetime.now(UTC).isoformat(),
            },
        )
        assert _absent_probe_due(payment, datetime.now(UTC)) is True

    def test_absent_backoff_progression_reaches_cap(self):
        """The interval ladder: geometric growth bounded by the 24h cap."""
        assert _absent_backoff_seconds(0) == 0
        assert _absent_backoff_seconds(1) == 300
        assert _absent_backoff_seconds(2) == 1200
        assert _absent_backoff_seconds(3) == 4800
        assert _absent_backoff_seconds(8) >= 86400
        assert _absent_backoff_seconds(100) == 86400

    def test_absent_probe_due_edges(self):
        """Unstamped rows are due; corrupt stamps fail open; fresh stamps wait."""
        now = datetime.now(UTC)
        assert _absent_probe_due(SimpleNamespace(status="failed", meta_data={}), now) is True
        assert (
            _absent_probe_due(
                SimpleNamespace(
                    status="failed", meta_data={META_ABSENT_PROBE_COUNT: 3, META_ABSENT_LAST_PROBE_AT: "not-a-date"}
                ),
                now,
            )
            is True
        )
        assert (
            _absent_probe_due(
                SimpleNamespace(
                    status="failed",
                    meta_data={META_ABSENT_PROBE_COUNT: 1, META_ABSENT_LAST_PROBE_AT: now.isoformat()},
                ),
                now,
            )
            is False
        )


@pytest.mark.unit
class TestSealedProbeTruthClassification:
    """#4521 respin 2 — list presence is NOT lock truth.

    The transaction table persists rejected proposal artifacts (same type,
    same job binding, block_height NULL, status='rejected') and a
    newest-first page can crowd an older confirmed lock out. Only a row
    with a sealing height AND status='confirmed' is found; absence needs a
    complete enumeration; anything ambiguous defers.
    """

    @staticmethod
    def _client(pages) -> MagicMock:
        client = TestAbsentProjectionTruthAndBackoff._truth_client(None, probe_pages=pages)
        client.post = AsyncMock(return_value={"success": True, "refund_tx_hash": "0xrefundtx"})
        return client

    def _run_one(self, sweep_session, client, job="job-cls"):
        _make_failed_payment(sweep_session, job, f"pay-{job}")
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)
        return _run(sweeper, client)

    def test_rejected_artifact_does_not_count_as_found(self, sweep_session):
        """Validator pin: rejected ESCROW_LOCK with block_height=None is not lock truth."""
        client = self._client([[{"transaction_id": 9, "block_height": None, "status": "rejected"}]])
        counts = self._run_one(sweep_session, client)
        assert counts["absent"] == 1
        assert counts["refunded"] == 0
        client.post.assert_not_awaited()

    def test_sealed_but_failed_row_does_not_count_as_found(self, sweep_session):
        """A height with status='failed' is a failed apply, not a lock."""
        client = self._client([[{"transaction_id": 9, "block_height": 88, "status": "failed"}]])
        counts = self._run_one(sweep_session, client)
        assert counts["absent"] == 1
        client.post.assert_not_awaited()

    def test_confirmed_sealed_row_counts_as_found(self, sweep_session):
        """Validator pin: confirmed sealed row IS lock truth — refund fires."""
        client = self._client([[{"transaction_id": 9, "block_height": 88, "status": "confirmed"}]])
        counts = self._run_one(sweep_session, client)
        assert counts["refunded"] == 1
        client.post.assert_awaited_once()

    def test_rejected_crowding_pages_back_to_confirmed_lock(self, sweep_session):
        """Validator completeness hazard: rejected spam must not crowd out an older lock.

        Page 1 is a FULL page of rejected artifacts (500 rows) so the probe
        must page with before_id to reach the confirmed lock on page 2.
        """
        rejected = [{"transaction_id": 1000 - i, "block_height": None, "status": "rejected"} for i in range(500)]
        confirmed = [{"transaction_id": 100, "block_height": 50, "status": "confirmed"}]
        client = self._client([rejected, confirmed])
        counts = self._run_one(sweep_session, client)
        assert counts["refunded"] == 1
        assert client.get_json.await_count >= 2  # proof the cursor paged

    def test_malformed_row_shape_defers_not_absent(self, sweep_session):
        """Validator pin: ambiguous shapes defer rather than prove absence."""
        client = self._client([["not-a-dict-row"]])
        counts = self._run_one(sweep_session, client)
        assert counts["deferred"] == 1
        assert counts["absent"] == 0

    def test_page_cap_defers_not_absent(self, sweep_session):
        """Beyond the page cap completeness is unprovable -> unknown -> defer."""
        full_page = [{"transaction_id": 5000 - i, "block_height": None, "status": "rejected"} for i in range(500)]
        # every page full and never short -> hits the 10-page cap
        client = self._client([full_page] * 11)
        counts = self._run_one(sweep_session, client)
        assert counts["deferred"] == 1
        assert counts["absent"] == 0

    def test_found_then_refund_failure_retries_next_cycle_full_cadence(self, sweep_session):
        """Validator secondary note: found + transient refund failure must not
        sit out the remaining backoff — the stamp is cleared on found."""
        _make_failed_payment(
            sweep_session,
            "job-cad",
            "pay-cad",
            meta_data={META_ABSENT_PROBE_COUNT: 1, META_ABSENT_LAST_PROBE_AT: datetime.now(UTC).isoformat()},
        )
        client = self._client([[{"transaction_id": 9, "block_height": 88, "status": "confirmed"}]])
        client.post = AsyncMock(side_effect=NetworkError("refund rpc down"))
        sweeper = StrandedEscrowRefundSweeper(session_factory=lambda: sweep_session, grace_seconds=900)

        # First sweep: row is stamped fresh so it is NOT a candidate yet —
        # age the stamp past its interval so it becomes due.
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-cad")
        payment.meta_data = {
            **payment.meta_data,
            META_ABSENT_LAST_PROBE_AT: (datetime.now(UTC) - timedelta(seconds=301)).isoformat(),
        }
        sweep_session.add(payment)
        sweep_session.commit()

        first = _run(sweeper, client)
        assert first["failed"] == 1  # refund POST raised -> failed count
        sweep_session.expire_all()
        payment = sweep_session.get(JobPayment, "pay-cad")
        assert payment.status == "failed"
        # The deep stamp was cleared on found: next sweep is a candidate again.
        assert META_ABSENT_PROBE_COUNT not in (payment.meta_data or {})

        second = _run(sweeper, client)
        assert second["candidates"] == 1
        assert second["failed"] == 1  # still failing, but still being retried
