"""#4985 — an exception escaping ``_propose_block`` after the mempool drain
must not silently lose the drained txs (MEMPOOL-DRAIN-LOSS-ON-ABORT-1).

Observed live on the drill2 rehearsal (#4982, incident A): a proposal that
collected 3/3 valid attestations died at ``_commit_and_record_block`` on
``sqlite3.OperationalError: database is locked``; the exception propagated
to ``_run_loop`` past every verdict-path requeue — the ``finally`` only
releases reservation markers. Every validator cycled rounds during the
stall, each drained its local copy and lost it: mempool empty mesh-wide,
requeue outbox/dead-letter empty (``record_requeue_failure`` is only
reachable inside ``_requeue_tx_list``, which never ran), no transaction
rows. Only manual resubmission recovered the txs.

The fix adds an exception boundary after the drain: unsealed txs go back
to the pool (``mempool.add`` re-runs admission, so sealed/outbid txs are
refused rather than duplicated) and decided rejections are persisted on
the proposal session after rollback — the same durable trail the verdict
aborts leave — before the exception propagates.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer

CHAIN = "exception-drain-fixture"

_engine = create_engine("sqlite://")


@contextmanager
def _null_session():
    yield None


@contextmanager
def _mock_session():
    # Real Session: BlockDeltaJournal.attach registers sqlalchemy events,
    # which a MagicMock cannot satisfy. No tables are needed — persistence
    # itself is spied and rollback() is a no-op on an empty transaction.
    with Session(_engine) as session:
        yield session


class _FakeMempool:
    """Records requeue ``add`` calls; ``batch_remove`` for reject eviction."""

    def __init__(self) -> None:
        self.added: list[str] = []
        self.removed: list[str] = []

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash

    def batch_remove(self, hashes, chain_id=None):
        self.removed.extend(hashes)
        return len(hashes)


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


def _proposer(monkeypatch, mempool: _FakeMempool, session_factory=_null_session) -> PoAProposer:
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1000,
        max_txs_per_block=100,
    )
    proposer = PoAProposer(config=config, session_factory=session_factory)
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
    monkeypatch.setattr(proposer, "_broadcast_block", _broadcast)
    proposer._test_block = block
    return proposer


def _collect_returning(pending, mempool_hashes, stale=()):
    def _collect(*_a, **kwargs):
        out = kwargs.get("mempool_hashes_out")
        if out is not None:
            out.update(mempool_hashes)
        return (list(pending), {}, {}, set(), list(stale))

    return _collect


def _persist_spy(proposer) -> list[tuple]:
    calls: list[tuple] = []

    def _spy(session, rejected, next_height, timestamp, *, commit):
        calls.append((session, list(rejected), next_height, commit))

    # Test double: record persist calls instead of writing rows.
    proposer._persist_rejected_txs = _spy  # noqa: SLF001
    return calls


@pytest.mark.asyncio
async def test_commit_exception_requeues_unsealed_and_persists_rejected(monkeypatch):
    """The drill2 signature: gates pass, block commit dies on a store error.

    Unsealed txs return to the pool; the apply-rejected tx is persisted
    (commit=True) instead of leaving only metric + eviction as its trace;
    the exception still propagates to the proposer loop.
    """
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool, session_factory=_mock_session)
    persist_calls = _persist_spy(proposer)

    ok_tx = _tx("0x" + "11" * 32, nonce=1)
    rejected_tx = _tx("0x" + "22" * 32, nonce=2)
    pending = [ok_tx, rejected_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))

    def _process(*args):
        args[6].append((rejected_tx, "nonce_gap_unfilled: Invalid nonce"))
        return ([ok_tx], set(), True)

    monkeypatch.setattr(proposer, "_process_proposal_txs", _process)
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))

    async def _gates_ok(*_a, **_k):
        return "ok"

    monkeypatch.setattr(proposer, "_run_gates_released", _gates_ok)

    def _commit_locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(proposer, "_commit_and_record_block", _commit_locked)

    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block()

    # Unsealed tx requeued; rejected tx stays terminal (not re-added).
    assert mempool.added == [ok_tx.tx_hash]
    # The pre-gates persist (commit=False) joins the block transaction and
    # dies with it; the exception path must re-persist standalone.
    commit_calls = [c for c in persist_calls if c[3] is True]
    assert len(commit_calls) == 1
    _session, persisted, _height, _commit = commit_calls[0]
    assert [tx.tx_hash for tx, _reason in persisted] == [rejected_tx.tx_hash]


@pytest.mark.asyncio
async def test_gates_exception_requeues_all_mempool_txs(monkeypatch):
    """An exception during the gates wait loses nothing either — every
    drained mempool tx (processed included; the session rolls back) goes
    back to the pool."""
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    tx_a = _tx("0x" + "33" * 32, nonce=1)
    tx_b = _tx("0x" + "44" * 32, nonce=2)
    pending = [tx_a, tx_b]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([tx_a, tx_b], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))

    async def _gates_raise(*_a, **_k):
        raise RuntimeError("attestation store failure")

    monkeypatch.setattr(proposer, "_run_gates_released", _gates_raise)

    with pytest.raises(RuntimeError, match="attestation store failure"):
        await proposer._propose_block()

    assert sorted(mempool.added) == sorted([tx_a.tx_hash, tx_b.tx_hash])


@pytest.mark.asyncio
async def test_exception_path_excludes_preregistered_db_rows(monkeypatch):
    """Pre-registered DB rows are re-collected every round and must never be
    re-added (unsigned synthetic content fails the bridge-lock gate) — same
    contract as the verdict aborts."""
    mempool = _FakeMempool()
    proposer = _proposer(monkeypatch, mempool)

    mempool_tx = _tx("0x" + "55" * 32, nonce=1)
    db_tx = _tx("0x" + "66" * 32, nonce=2)  # not in mempool_hashes
    pending = [mempool_tx, db_tx]

    monkeypatch.setattr(
        proposer, "_collect_proposal_txs", _collect_returning(pending, {mempool_tx.tx_hash})
    )
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_a, **_k: ([mempool_tx], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))

    async def _gates_ok(*_a, **_k):
        return "ok"

    monkeypatch.setattr(proposer, "_run_gates_released", _gates_ok)

    def _commit_locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(proposer, "_commit_and_record_block", _commit_locked)

    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block()

    assert mempool.added == [mempool_tx.tx_hash]
    assert db_tx.tx_hash not in mempool.added
