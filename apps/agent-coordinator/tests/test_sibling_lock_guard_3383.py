"""#3383 pins: an orphan/terminal sweep candidate must never adopt, refund,
or demote onto a chain lock that belongs to a NEWER same-task row.

A same-``task_id`` resubmission creates a second escrow row; when the new
row's lock seals while an older sibling is still sweep-eligible, the chain
record under that task id is the SIBLING's lock. Before this fix the older
row's ``record_matches_entry`` check passed on parties/amount alone (its own
``tx_hash_lock`` was never recorded — the ambiguous-submit case) and the
sweeper adopted or refunded the sibling's live escrow.

Guards under test:

* ``chain_lock_owned_by_sibling`` — another non-terminal row for the same
  task already records the record's ``lock_tx_hash``/``contract_id``.
* ``chain_lock_postdates_candidate`` — a newer same-task sibling row was
  created before the chain lock's ``created_at``, so the lock can only be
  the sibling's.
* The REJECTED adopt arm is dropped unless the row recorded the very lock
  hash the chain record carries (proof the rejection verdict was wrong);
  REJECTED rows keep their refund arm.
* REJECTED rows rehydrate on restart (``escrow_store._ACTIVE_STATUSES``).
"""

from __future__ import annotations

import os
import time
from datetime import datetime, UTC
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import httpx  # noqa: E402

from agent_app.services.chain_escrow import ChainEscrowClient  # noqa: E402
from agent_app.services.orphan_escrow_sweeper import OrphanedTaskEscrowSweeper  # noqa: E402
from agent_app.services.terminal_settle_sweeper import TerminalSettleSweeper  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402
from aitbc.utils.units import units_to_ait  # noqa: E402

CHAIN_ID = "ait-test-chain"
TASK_ID = "atask_20261128120000_sibling1"
LOCK_HASH = "0x" + "cd" * 32
SIBLING_LOCK_HASH = "0x" + "ef" * 32


def _pending_entry(escrow: PaymentEscrow, task_id: str = TASK_ID, age: float = 10_000.0, created_at: float | None = None):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester="0xBuyer",
        agent="0xAgent",
        amount=100,
        fee=1,
    )
    entry.created_at = created_at if created_at is not None else time.time() - age
    return entry


def _locked_sibling(escrow: PaymentEscrow, task_id: str = TASK_ID, lock_hash: str = SIBLING_LOCK_HASH, age: float = 5_000.0):
    """A NEWER same-task row whose lock sealed on-chain (E2 in the repro)."""
    entry = _pending_entry(escrow, task_id=task_id, age=age)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: lock_hash)
    return entry


def _live_record(task_id: str = TASK_ID, created_at: str | None = None, lock_hash: str = LOCK_HASH) -> dict:
    record = {
        "job_id": task_id,
        "contract_id": "contract-1",
        "state": "funded",
        "status": "locked",
        "buyer": "0xBuyer",
        "provider": "0xAgent",
        "amount": str(units_to_ait(100)),
        "released_amount": "0",
        "lock_tx_hash": lock_hash,
        "created_at": created_at or "2026-11-28T12:00:00+00:00",
    }
    return record


class _ChainHandler:
    """MockTransport handler: scripted escrow GET + refund POST."""

    def __init__(self, records: dict[str, dict | None]):
        self.records = records
        self.refunds: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/rpc/escrow/"):
            job_id = path.rsplit("/", 1)[-1]
            record = self.records.get(job_id)
            if record is None:
                return httpx.Response(404, json={"detail": "not found"}, request=request)
            return httpx.Response(200, json=record, request=request)
        if request.method == "POST" and path.endswith("/refund"):
            self.refunds.append(path.split("/")[-2])
            return httpx.Response(200, json={"success": True, "refund_tx_hash": "0x" + "ff" * 32}, request=request)
        return httpx.Response(404, json={"detail": "unrouted"}, request=request)


def _client(handler: _ChainHandler) -> ChainEscrowClient:
    return ChainEscrowClient("http://rpc.test", api_key="api-key", transport=httpx.MockTransport(handler))


def _orphan_sweeper(escrow: PaymentEscrow, client: ChainEscrowClient, lb=None) -> OrphanedTaskEscrowSweeper:
    return OrphanedTaskEscrowSweeper(
        payment_escrow=escrow,
        escrow_rpc=client,
        load_balancer=lb,
        grace_seconds=900.0,
        batch_size=25,
    )


def _distributed_lb():
    lb = MagicMock()
    lb.get_assignment = MagicMock(return_value=MagicMock(status="pending"))
    return lb


class TestOrphanSiblingGuard:
    def test_adopt_refused_when_sibling_owns_lock_hash(self):
        """E1 PENDING (ambiguous submit) + E2 LOCKED holding the record's
        lock hash: the live lock is E2's — E1 must not adopt it."""
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0)
        _locked_sibling(escrow, lock_hash=LOCK_HASH, age=5_000.0)
        handler = _ChainHandler({TASK_ID: _live_record(lock_hash=LOCK_HASH)})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=_distributed_lb())

        counts = sweeper.run_once()

        assert counts["adopted"] == 0
        assert counts["refunded"] == 0
        assert counts["skipped"] == 1
        assert handler.refunds == []
        refreshed = escrow.get_escrow(e1.escrow_id)
        assert refreshed.status == EscrowStatus.PENDING
        assert refreshed.metadata["chain_lock_owned_by_sibling"] is True

    def test_refund_refused_when_sibling_owns_lock_hash(self):
        """Same ownership, but the task was never distributed — refunding
        would drain the sibling's live escrow."""
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0)
        _locked_sibling(escrow, lock_hash=LOCK_HASH, age=5_000.0)
        handler = _ChainHandler({TASK_ID: _live_record(lock_hash=LOCK_HASH)})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=MagicMock(get_assignment=MagicMock(return_value=None)))

        counts = sweeper.run_once()

        assert counts["refunded"] == 0
        assert counts["adopted"] == 0
        assert counts["skipped"] == 1
        assert handler.refunds == []
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.PENDING

    def test_adopt_refused_when_lock_postdates_newer_sibling(self):
        """E2 is still PENDING (its own submit also ambiguous — no lock hash
        recorded yet) but was created before the chain lock's created_at:
        the lock can only be E2's. E1 must skip; E2 — the rightful owner —
        is the row that adopts."""
        lock_ts = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC).timestamp()
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0, created_at=lock_ts - 20_000.0)
        e2 = _pending_entry(escrow, age=5_000.0, created_at=lock_ts - 1_000.0)
        handler = _ChainHandler({TASK_ID: _live_record(created_at="2026-11-28T12:00:00+00:00")})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=_distributed_lb())

        counts = sweeper.run_once()

        assert counts["adopted"] == 1  # E2 heals its own lock
        assert counts["skipped"] >= 1  # E1 refused
        assert handler.refunds == []
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.PENDING
        assert escrow.get_escrow(e1.escrow_id).metadata["chain_lock_owned_by_sibling"] is True
        assert escrow.get_escrow(e2.escrow_id).status == EscrowStatus.LOCKED

    def test_single_row_delayed_seal_still_adopts(self):
        """The legit #2998 heal must survive: one PENDING row, lock sealed
        later, no sibling → adopt proceeds even though the lock postdates
        the row's creation."""
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0)
        handler = _ChainHandler({TASK_ID: _live_record()})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=_distributed_lb())

        counts = sweeper.run_once()

        assert counts["adopted"] == 1
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.LOCKED


class TestRejectedAdoptArm:
    def test_rejected_without_lock_hash_cannot_adopt(self):
        """A REJECTED row that never recorded a lock hash can never prove
        the live chain lock is its own — distributed or not, it must not
        adopt. With no distribution it takes the refund arm instead."""
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0)
        e1.status = EscrowStatus.REJECTED
        handler = _ChainHandler({TASK_ID: _live_record()})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=_distributed_lb())

        counts = sweeper.run_once()

        assert counts["adopted"] == 0
        assert counts["refunded"] == 1
        assert len(handler.refunds) == 1
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.REFUNDED

    def test_rejected_with_matching_lock_hash_adopts(self):
        """REJECTED + the record's exact lock hash = proof the rejection
        verdict was wrong — the adopt heal still applies."""
        escrow = PaymentEscrow()
        e1 = _pending_entry(escrow, age=10_000.0)
        e1.status = EscrowStatus.REJECTED
        e1.tx_hash_lock = LOCK_HASH
        handler = _ChainHandler({TASK_ID: _live_record(lock_hash=LOCK_HASH)})
        sweeper = _orphan_sweeper(escrow, _client(handler), lb=_distributed_lb())

        counts = sweeper.run_once()

        assert counts["adopted"] == 1
        refreshed = escrow.get_escrow(e1.escrow_id)
        assert refreshed.status == EscrowStatus.LOCKED
        assert refreshed.tx_hash_lock == LOCK_HASH


def _terminal_no_hash_entry(escrow: PaymentEscrow, task_id: str = TASK_ID, age: float = 10_000.0):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester="0xBuyer",
        agent="0xAgent",
        amount=100,
    )
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "cc" * 32)
    escrow.refund(entry.escrow_id)  # bookkeeping terminal, no settle hash
    entry = escrow.get_escrow(entry.escrow_id)
    entry.created_at = time.time() - age
    entry.locked_at = time.time() - age
    entry.metadata["refunded_at"] = time.time() - age
    entry.tx_hash_lock = None
    entry.contract_id = None
    return entry


class TestTerminalSiblingGuard:
    def test_demote_refused_when_sibling_owns_lock(self):
        """Terminal row + live chain lock owned by a newer LOCKED sibling:
        demoting would hand the expire sweep a refund target for the
        sibling's escrow."""
        escrow = PaymentEscrow()
        e1 = _terminal_no_hash_entry(escrow)
        _locked_sibling(escrow, lock_hash=SIBLING_LOCK_HASH, age=5_000.0)
        record = _live_record(lock_hash=SIBLING_LOCK_HASH)
        record.pop("created_at", None)
        handler = _ChainHandler({TASK_ID: record})
        sweeper = TerminalSettleSweeper(
            payment_escrow=escrow,
            escrow_rpc=_client(handler),
            grace_seconds=900.0,
            batch_size=25,
        )

        counts = sweeper.run_once()

        assert counts["demoted"] == 0
        assert counts["skipped"] == 1
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.REFUNDED

    def test_demote_refused_when_lock_postdates_sibling(self):
        """Sibling still PENDING/hash-less but newer than the terminal row
        and older than the chain lock — the lock is the sibling's."""
        lock_ts = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC).timestamp()
        escrow = PaymentEscrow()
        e1 = _terminal_no_hash_entry(escrow, age=10_000.0)
        e1.created_at = lock_ts - 20_000.0
        sibling = _pending_entry(escrow, age=5_000.0, created_at=lock_ts - 1_000.0)
        sibling.tx_hash_lock = None
        record = _live_record(created_at="2026-11-28T12:00:00+00:00")
        handler = _ChainHandler({TASK_ID: record})
        sweeper = TerminalSettleSweeper(
            payment_escrow=escrow,
            escrow_rpc=_client(handler),
            grace_seconds=900.0,
            batch_size=25,
        )

        counts = sweeper.run_once()

        assert counts["demoted"] == 0
        assert counts["skipped"] >= 1
        assert escrow.get_escrow(e1.escrow_id).status == EscrowStatus.REFUNDED
