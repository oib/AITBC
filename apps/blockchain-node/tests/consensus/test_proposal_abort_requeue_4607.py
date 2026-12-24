"""#4607 — drained-but-unsealed txs must return to the mempool on abort.

``drain``/``peek_reserve`` selection removes (or reserves) mempool rows up
front. Every proposal exit that does not seal the block used to drop the
non-rejected remainder silently: no sealed row, no ``rejected`` row, no
mempool entry — the tx just vanished. For a wallet-signed ``bridge lock``
that meant the ``CrossChainTransfer`` stayed ``pending`` forever and
``bridge unlock`` refused with "not yet sealed" (S22 replay step 7).

The fix requeues every drained tx that came from the mempool and was not
rejected, on each designed abort path (post-collect abort, apply abort,
all-invalid abort, and gate failure/abort). Pre-registered DB rows are
excluded — they are re-collected every round, and re-adding their unsigned
synthetic content would fail the v9 bridge-lock gate.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.metrics import metrics_registry

CHAIN = "requeue-fixture"


@contextmanager
def _null_session():
    yield None


class _FakeMempool:
    """Records requeue ``add`` calls; ``batch_remove`` for reject eviction."""

    def __init__(self) -> None:
        self.added: list[str] = []
        self.removed: list[str] = []
        self.parked: list[tuple[str, str]] = []

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash

    def batch_remove(self, hashes, chain_id=None):
        self.removed.extend(hashes)
        return len(hashes)


class _StoreDownMempool(_FakeMempool):
    """#4659: ``add`` raises (transient store error); failures must park in
    the durable outbox via ``record_requeue_failure`` instead of vanishing."""

    def add(self, tx, chain_id=None, tx_hash=None):
        raise RuntimeError("simulated store error")

    def record_requeue_failure(self, chain_id, tx_hash, content, error):
        self.parked.append((tx_hash, error))


class _PersistDownMempool(_StoreDownMempool):
    """Both ``add`` and ``record_requeue_failure`` fail — must increment
    ``mempool_requeue_persist_failed_total`` (#4659 double-failure)."""

    def record_requeue_failure(self, chain_id, tx_hash, content, error):
        raise RuntimeError("outbox write failed")


def _tx(tx_hash: str, *, nonce: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        tx_hash=tx_hash,
        content={
            "from": "0x" + "aa" * 20,
            "to": "0x" + "bb" * 20,
            "type": "TRANSFER",
            "amount": 1,
            "fee": 1,
            "nonce": nonce,
        },
        received_at=1.0,
        fee=1,
        size_bytes=1,
    )


def _proposer(monkeypatch, mempool: _FakeMempool) -> PoAProposer:
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1000,
        max_txs_per_block=100,
    )
    proposer = PoAProposer(config=config, session_factory=_null_session)
    proposer._logger = MagicMock()

    head = SimpleNamespace()
    head.timestamp = datetime.now(UTC)
    block = SimpleNamespace()
    block.block_metadata = ""

    async def _passes_early_gates(*_args, **_kwargs):
        return mempool

    async def _broadcast(*_args, **_kwargs):
        return True

    monkeypatch.setattr(proposer, "_passes_early_gates", _passes_early_gates)
    monkeypatch.setattr(proposer, "_resolve_proposal_head", lambda *_: (head, 1, b"parent", 1))
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "0" * 40, 0))
    monkeypatch.setattr(proposer, "_persist_rejected_txs", lambda *_a, **_k: None)
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: "sig")
    monkeypatch.setattr(proposer, "_commit_and_record_block", lambda *_: None)
    monkeypatch.setattr(proposer, "_broadcast_block", _broadcast)
    proposer._test_block = block
    return proposer


def _collect_returning(pending, mempool_hashes, stale=()):
    def _collect(*_a, **kwargs):
        out = kwargs.get("mempool_hashes_out")
        if out is not None:
            out.update(mempool_hashes)
        return (list(pending), {}, {}, set(), list(stale), [])

    return _collect


@pytest.mark.asyncio
async def test_gates_failed_requeues_unsealed_mempool_txs(monkeypatch):
    """The #4607 path: apply succeeded, consensus gates failed — the drained
    lock must go back to the pool, not vanish with its transfer pending."""
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    ok_tx = _tx("0x" + "11" * 32, nonce=1)
    rejected_tx = _tx("0x" + "22" * 32, nonce=2)
    pre_registered_tx = _tx("0x" + "33" * 32, nonce=3)  # DB row, not mempool
    pending = [ok_tx, rejected_tx, pre_registered_tx]
    # Only the first two came from the mempool drain.
    mempool_hashes = {ok_tx.tx_hash, rejected_tx.tx_hash}

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, mempool_hashes))

    def _process(*args):
        args[6].append((rejected_tx, "apply rejected"))
        return ([ok_tx], set(), True)

    async def _gates_failed(*_a, **_k):
        return "gates_failed"

    monkeypatch.setattr(proposer, "_process_proposal_txs", _process)
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates_failed)

    result = await proposer._propose_block()

    assert result is False
    # ok_tx requeued; rejected_tx keeps its terminal row; the pre-registered
    # DB row is re-collected next round and must not be re-added unsigned.
    assert mempool.added == [ok_tx.tx_hash]
    assert rejected_tx.tx_hash in mempool.removed


@pytest.mark.asyncio
async def test_apply_abort_requeues_non_rejected(monkeypatch):
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    ok_tx = _tx("0x" + "44" * 32, nonce=1)
    rejected_tx = _tx("0x" + "55" * 32, nonce=2)
    pending = [ok_tx, rejected_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))

    def _process(*args):
        args[6].append((rejected_tx, "apply rejected"))
        return ([], set(), False)

    monkeypatch.setattr(proposer, "_process_proposal_txs", _process)

    result = await proposer._propose_block()

    assert result is False
    assert mempool.added == [ok_tx.tx_hash]


@pytest.mark.asyncio
async def test_post_collect_abort_requeues_all_mempool_txs(monkeypatch):
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    tx_a = _tx("0x" + "66" * 32, nonce=1)
    tx_b = _tx("0x" + "77" * 32, nonce=2)
    pending = [tx_a, tx_b]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))

    async def _abort(*_a, **_k):
        return None

    monkeypatch.setattr(proposer, "_resolve_post_collect_proposal", _abort)

    result = await proposer._propose_block()

    assert result is False
    assert mempool.added == [tx_a.tx_hash, tx_b.tx_hash]


@pytest.mark.asyncio
async def test_successful_proposal_does_not_requeue(monkeypatch):
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    ok_tx = _tx("0x" + "99" * 32, nonce=1)
    pending = [ok_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {ok_tx.tx_hash}))
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([ok_tx], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))

    async def _gates_ok(*_a, **_k):
        return "ok"

    monkeypatch.setattr(proposer, "_run_gates_released", _gates_ok)

    result = await proposer._propose_block()

    assert result is True
    assert mempool.added == []


@pytest.mark.asyncio
async def test_successful_proposal_requeues_nonce_deferred(monkeypatch):
    """#4810: a tx withheld from ``rejected`` as nonce-ahead is
    drained-but-unsealed — once the block is durable it must return to the
    pool so the next proposal can seal it when the gap fills."""
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    sealed_tx = _tx("0x" + "dd" * 32, nonce=1)
    deferred_tx = _tx("0x" + "ee" * 32, nonce=2)
    pending = [sealed_tx, deferred_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))
    # Post-filter state: the nonce-ahead tx is in neither processed nor
    # rejected — exactly what _process_proposal_txs leaves behind for it.
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([sealed_tx], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))

    async def _gates_ok(*_a, **_k):
        return "ok"

    monkeypatch.setattr(proposer, "_run_gates_released", _gates_ok)

    result = await proposer._propose_block()

    assert result is True
    assert mempool.added == [deferred_tx.tx_hash]


@pytest.mark.asyncio
async def test_failed_requeue_parks_tx_in_outbox(monkeypatch):
    """#4659 storage-failure injection: when ``mempool.add`` raises on the
    requeue path, the tx must be recorded for durable recovery — the audit's
    missing 'requeue storage failure' case."""
    mempool = _StoreDownMempool()
    proposer = _proposer(monkeypatch, mempool)

    ok_tx = _tx("0x" + "aa" * 32, nonce=1)
    pending = [ok_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {ok_tx.tx_hash}))

    async def _gates_failed(*_a, **_k):
        return "gates_failed"

    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([ok_tx], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates_failed)

    result = await proposer._propose_block()

    assert result is False
    # add() raised for every attempt — nothing requeued inline, but the tx
    # was parked for the outbox retry instead of being silently lost.
    assert mempool.added == []
    assert [h for h, _ in mempool.parked] == [ok_tx.tx_hash]


@pytest.mark.asyncio
async def test_failed_requeue_double_failure_increments_persist_metric(monkeypatch):
    """When ``add`` and ``record_requeue_failure`` both fail, operators need a
    counter — not only an error log — to catch silent tx loss."""
    before = metrics_registry._counters.get("mempool_requeue_persist_failed_total", 0.0)  # noqa: SLF001
    mempool = _PersistDownMempool()
    proposer = _proposer(monkeypatch, mempool)

    ok_tx = _tx("0x" + "bb" * 32, nonce=1)
    pending = [ok_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {ok_tx.tx_hash}))

    async def _gates_failed(*_a, **_k):
        return "gates_failed"

    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([ok_tx], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates_failed)

    result = await proposer._propose_block()

    assert result is False
    assert mempool.parked == []
    assert metrics_registry._counters.get("mempool_requeue_persist_failed_total") == before + 1  # noqa: SLF001


def test_select_mempool_txs_retries_outbox_before_selecting(monkeypatch):
    """#4659: proposal selection retries parked requeue rows first, so a tx
    recovered from the outbox can be drained/reserved in the same round."""
    proposer = _proposer(monkeypatch, _FakeMempool())
    retried: list[str] = []

    class _OutboxMempool:
        def pending_tx_hashes(self, chain_id):
            return set()

        def retry_requeue_outbox(self, chain_id):
            retried.append(chain_id)
            return 0

        def drain(self, max_count, max_bytes, chain_id=None):
            return []

    pending, _mempool_hashes = proposer._select_mempool_txs(None, _OutboxMempool(), 10, 1000)

    assert pending == []
    assert retried == [CHAIN]
