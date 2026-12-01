"""#3386 pins: bookkeeping-only PENDING rows starve the orphan sweeper.

``run_once`` used to select the oldest-due ``batch_size`` entries ordered by
``created_at``. Bookkeeping-only PENDING rows (submission carried no lock
anchor — they can never strand an on-chain lock) never expire and never
leave the eligible set, so a large enough population pins the head of every
batch and real orphans are never examined.

The fix has three parts, each pinned here:

* the batch is ordered by last-probe time (never-probed first) instead of
  ``created_at``, giving round-robin coverage regardless of row age;
* definitive lock-less chain proofs — a 404 record or an already-settled
  record, outcomes that can never grow a live lock later — are counted in
  ``orphan_probe_misses``; after ``_MAX_LOCKLESS_PROOFS`` the row leaves the
  candidate set for good while staying PENDING (harmless bookkeeping);
* ambiguous non-stranded records, RPC failures and mid-flight states do NOT
  count — the lock may still be sealing.
"""

from __future__ import annotations

import os
import time
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import httpx  # noqa: E402

from agent_app.services import orphan_escrow_sweeper as _sweeper_mod  # noqa: E402
from agent_app.services.chain_escrow import ChainEscrowClient  # noqa: E402
from agent_app.services.orphan_escrow_sweeper import (  # noqa: E402
    META_ORPHAN_PROBE_AT,
    OrphanedTaskEscrowSweeper,
)

# Resolved via getattr so the pins still *run* on the unfixed sweeper and
# die on assertions rather than at import — the mutation check stays
# behavioral. The metadata key string and proof cap are the contract.
META_ORPHAN_PROBE_MISSES = getattr(_sweeper_mod, "META_ORPHAN_PROBE_MISSES", "orphan_probe_misses")
_MAX_LOCKLESS_PROOFS = getattr(_sweeper_mod, "_MAX_LOCKLESS_PROOFS", 3)

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402
from aitbc.utils.units import units_to_ait  # noqa: E402

CHAIN_ID = "ait-test-chain"
TASK_BOOK_A = "atask_book_a"
TASK_BOOK_B = "atask_book_b"
TASK_ORPHAN = "atask_orphan"
TASK_AMBIG = "atask_ambig"
SETTLEMENT_KEY = "test-settlement-key"


def _pending_entry(escrow: PaymentEscrow, task_id: str, age: float = 10_000.0):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester="0xBuyer",
        agent="0xAgent",
        amount=100,
        fee=1,
    )
    entry.created_at = time.time() - age
    return entry


def _live_record(task_id: str) -> dict:
    return {
        "job_id": task_id,
        "contract_id": "contract-1",
        "state": "funded",
        "status": "locked",
        "buyer": "0xBuyer",
        "provider": "0xAgent",
        "amount": str(units_to_ait(100)),
        "released_amount": "0",
        "lock_tx_hash": "0x" + "cd" * 32,
        "created_at": "2026-11-26T10:16:08+00:00",
    }


class _ChainHandler:
    """Per-task scripted handler: ``records`` serves 200s, missing keys 404,
    ``fail_ids`` get a 500. POST /refund always succeeds."""

    def __init__(self, records: dict[str, dict | None], fail_ids: set[str] | None = None):
        self.records = records
        self.fail_ids = fail_ids or set()
        self.gets: list[str] = []
        self.refunds: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/rpc/escrow/"):
            job_id = path.rsplit("/", 1)[-1]
            self.gets.append(job_id)
            if job_id in self.fail_ids:
                return httpx.Response(500, json={"detail": "down"}, request=request)
            record = self.records.get(job_id)
            if record is None:
                return httpx.Response(404, json={"detail": "not found"}, request=request)
            return httpx.Response(200, json=record, request=request)
        if request.method == "POST" and path.endswith("/refund"):
            job_id = path.split("/")[-2]
            self.refunds.append(job_id)
            return httpx.Response(200, json={"success": True, "refund_tx_hash": "0x" + "ef" * 32}, request=request)
        return httpx.Response(404, json={"detail": "unrouted"}, request=request)


def _client(handler: _ChainHandler) -> ChainEscrowClient:
    return ChainEscrowClient(
        "http://rpc.test",
        api_key="api-key",
        settlement_api_key=SETTLEMENT_KEY,
        transport=httpx.MockTransport(handler),
    )


def _sweeper(escrow: PaymentEscrow, client: ChainEscrowClient, **kwargs) -> OrphanedTaskEscrowSweeper:
    lb = MagicMock()
    lb.get_assignment = MagicMock(return_value=None)
    return OrphanedTaskEscrowSweeper(
        payment_escrow=escrow,
        escrow_rpc=client,
        load_balancer=lb,
        grace_seconds=kwargs.pop("grace_seconds", 900.0),
        batch_size=kwargs.pop("batch_size", 25),
        **kwargs,
    )


def _age_probe_stamp(entry, seconds: float) -> None:
    """Make a stamped row due for re-probe again."""
    entry.metadata[META_ORPHAN_PROBE_AT] = time.time() - seconds


class TestLocklessRetirement:
    def test_404_probes_count_misses_and_row_retires(self):
        """A bookkeeping-only row (chain 404 forever) accrues one miss per
        probe and leaves the candidate set after _MAX_LOCKLESS_PROOFS —
        while staying PENDING, since no on-chain funds can exist."""
        escrow = PaymentEscrow()
        entry = _pending_entry(escrow, TASK_BOOK_A)
        handler = _ChainHandler({})
        sweeper = _sweeper(escrow, _client(handler))

        for _ in range(_MAX_LOCKLESS_PROOFS):
            counts = sweeper.run_once()
            assert counts["skipped"] == 1
            _age_probe_stamp(entry, 10_000.0)

        assert entry.metadata[META_ORPHAN_PROBE_MISSES] == _MAX_LOCKLESS_PROOFS
        assert entry.status == EscrowStatus.PENDING

        # Retired: no further chain reads, no candidates.
        gets_before = len(handler.gets)
        assert sweeper.run_once()["candidates"] == 0
        assert len(handler.gets) == gets_before

    def test_settled_record_counts_as_lockless(self):
        """An already-settled chain record can never grow a live lock —
        same definitive proof as a 404."""
        escrow = PaymentEscrow()
        entry = _pending_entry(escrow, TASK_BOOK_A)
        settled = _live_record(TASK_BOOK_A)
        settled["state"] = "released"
        settled["released_at"] = "2026-11-26T11:00:00+00:00"
        handler = _ChainHandler({TASK_BOOK_A: settled})
        sweeper = _sweeper(escrow, _client(handler))

        sweeper.run_once()

        assert entry.metadata[META_ORPHAN_PROBE_MISSES] == 1

    def test_ambiguous_record_does_not_count(self):
        """A non-stranded record that is NOT settled (released_amount > 0,
        no settle timestamp) is ambiguous — it must not accrue lock-less
        proofs."""
        escrow = PaymentEscrow()
        entry = _pending_entry(escrow, TASK_AMBIG)
        ambiguous = _live_record(TASK_AMBIG)
        ambiguous["released_amount"] = "0.5"
        handler = _ChainHandler({TASK_AMBIG: ambiguous})
        sweeper = _sweeper(escrow, _client(handler))

        sweeper.run_once()

        assert META_ORPHAN_PROBE_MISSES not in entry.metadata
        _age_probe_stamp(entry, 10_000.0)
        sweeper.run_once()
        assert META_ORPHAN_PROBE_MISSES not in entry.metadata

    def test_rpc_failure_does_not_count(self):
        """A failed chain read proves nothing about the lock — no miss."""
        escrow = PaymentEscrow()
        entry = _pending_entry(escrow, TASK_BOOK_A)
        handler = _ChainHandler({}, fail_ids={TASK_BOOK_A})
        sweeper = _sweeper(escrow, _client(handler))

        sweeper.run_once()

        assert META_ORPHAN_PROBE_MISSES not in entry.metadata


class TestProbeOrderedBatch:
    def test_batch_orders_by_last_probe_not_created_at(self):
        """With batch_size=1 the row probed longest ago goes first —
        created_at no longer pins the head. Row A is older but was probed
        more recently than row B."""
        escrow = PaymentEscrow()
        older = _pending_entry(escrow, TASK_BOOK_A, age=30_000.0)
        newer = _pending_entry(escrow, TASK_BOOK_B, age=20_000.0)
        older.metadata[META_ORPHAN_PROBE_AT] = time.time() - 5_000.0
        newer.metadata[META_ORPHAN_PROBE_AT] = time.time() - 8_000.0
        handler = _ChainHandler({})
        sweeper = _sweeper(escrow, _client(handler), batch_size=1)

        sweeper.run_once()

        # newer was probed longer ago → it wins the single slot despite
        # being younger.
        assert handler.gets == [TASK_BOOK_B]

    def test_never_probed_rows_sort_before_probed_ones(self):
        """Never-probed rows (probe stamp absent → 0.0) lead the batch,
        created_at breaking ties among them."""
        escrow = PaymentEscrow()
        probed = _pending_entry(escrow, TASK_BOOK_A, age=30_000.0)
        probed.metadata[META_ORPHAN_PROBE_AT] = time.time() - 5_000.0
        _pending_entry(escrow, TASK_BOOK_B, age=20_000.0)  # never probed, younger
        handler = _ChainHandler({})
        sweeper = _sweeper(escrow, _client(handler), batch_size=1)

        sweeper.run_once()

        # Never-probed (stamp 0.0) leads despite being younger — created_at
        # ordering would have picked the older probed row.
        assert handler.gets == [TASK_BOOK_B]

    def test_lockless_rows_do_not_starve_real_orphan(self):
        """Headline scenario: enough bookkeeping-only rows to fill the
        batch used to starve a real orphan forever. With exhaustion they
        retire after _MAX_LOCKLESS_PROOFS probes and the orphan is reached.
        """
        escrow = PaymentEscrow()
        books = [_pending_entry(escrow, f"atask_book_{i}", age=30_000.0 - i) for i in range(3)]
        orphan = _pending_entry(escrow, TASK_ORPHAN, age=10_000.0)
        records = {TASK_ORPHAN: _live_record(TASK_ORPHAN)}
        handler = _ChainHandler(records)
        sweeper = _sweeper(escrow, _client(handler), batch_size=3)

        # Pass 1: all rows never-probed → created_at order; the three oldest
        # (bookkeeping) rows fill the batch, the orphan waits.
        first = sweeper.run_once()
        assert first["candidates"] == 3
        assert TASK_ORPHAN not in handler.gets

        # Pass 2: last-probe ordering puts the never-probed orphan FIRST —
        # it is refunded even though the bookkeeping rows are older.
        for entry in books:
            _age_probe_stamp(entry, 10_000.0)
        second = sweeper.run_once()
        assert second["refunded"] == 1
        assert handler.refunds == [TASK_ORPHAN]
        assert escrow.get_escrow(orphan.escrow_id).status == EscrowStatus.REFUNDED

        # The bookkeeping rows keep accruing lock-less proofs on cadence and
        # retire permanently — they stay PENDING (no funds can exist) but no
        # longer consume batch slots.
        for _ in range(_MAX_LOCKLESS_PROOFS + 1):
            for entry in books:
                _age_probe_stamp(entry, 10_000.0)
            sweeper.run_once()
        assert all(e.metadata.get(META_ORPHAN_PROBE_MISSES) == _MAX_LOCKLESS_PROOFS for e in books)
        assert all(e.status == EscrowStatus.PENDING for e in books)
        gets_before = len(handler.gets)
        assert sweeper.run_once()["candidates"] == 0
        assert len(handler.gets) == gets_before
