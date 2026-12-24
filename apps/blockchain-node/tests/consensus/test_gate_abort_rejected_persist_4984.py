"""#4984 — a ``gates_failed``/``abort`` verdict must persist rejected txs
(ABORT-REJECTED-TX-LOSS-1).

Observed live on the drill2 rehearsal (#4982, incident B): under v34's
nonce-gap bound, ``nonce_gap_unfilled`` rejections decided during a
proposal whose consensus gates then failed were evicted from the mempool
and counted in ``mempool_nonce_gap_unfilled_total`` — but left no durable
record: ``/rpc/transaction`` 404, no ``transaction`` row, no
``rejected_txs`` in any block. The success path's ``commit=False``
persist joins the block transaction and rolls back with it, and the
gates_failed/abort branch was the only exit that evicted rejected txs
without a standalone ``commit=True`` persist — its sibling aborts
(apply_abort, all_invalid_abort) already do exactly that "so they survive
the abort".

The fix rolls the session back first — with
``proposer_release_write_lock_during_gates`` off (the default) it still
carries the applied state, and a bare commit would persist an unsealed
state transition — then persists the rejection records standalone.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer

CHAIN = "gate-abort-persist-fixture"

_engine = create_engine("sqlite://")


class _FakeMempool:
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


def _proposer(monkeypatch, mempool: _FakeMempool, session_factory, events: list[str]) -> PoAProposer:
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

    monkeypatch.setattr(proposer, "_passes_early_gates", _passes_early_gates)
    monkeypatch.setattr(proposer, "_resolve_proposal_head", lambda *_: (head, 1, b"parent", 1))
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "0" * 40, 0))
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: "sig")
    proposer._test_block = block
    return proposer


def _collect_returning(pending, mempool_hashes):
    def _collect(*_a, **kwargs):
        out = kwargs.get("mempool_hashes_out")
        if out is not None:
            out.update(mempool_hashes)
        return (list(pending), {}, {}, set(), [], [])

    return _collect


def _persist_spy(proposer, events: list[str]) -> list[tuple]:
    calls: list[tuple] = []

    def _spy(session, rejected, next_height, timestamp, *, commit):
        events.append(f"persist:{commit}")
        calls.append((session, list(rejected), next_height, commit))

    # Test double: record persist calls instead of writing rows.
    proposer._persist_rejected_txs = _spy  # noqa: SLF001
    return calls


def _session_factory_spying_rollback(events: list[str]):
    @contextmanager
    def _factory():
        with Session(_engine) as session:
            original_rollback = session.rollback

            def _rollback_spy(*args, **kwargs):
                events.append("rollback")
                return original_rollback(*args, **kwargs)

            session.rollback = _rollback_spy  # type: ignore[method-assign]
            yield session

    return _factory


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["gates_failed", "abort"])
async def test_gate_abort_persists_rejected_txs(monkeypatch, verdict):
    """Both abort verdicts must leave the same durable trail as the sibling
    abort branches: rollback (sanitize the session), then standalone
    commit=True persist of the rejection records."""
    mempool = _FakeMempool()
    events: list[str] = []
    proposer = _proposer(monkeypatch, mempool, _session_factory_spying_rollback(events), events)
    persist_calls = _persist_spy(proposer, events)

    ok_tx = _tx("0x" + "11" * 32, nonce=1)
    rejected_tx = _tx("0x" + "22" * 32, nonce=2)
    pending = [ok_tx, rejected_tx]

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect_returning(pending, {t.tx_hash for t in pending}))

    def _process(*args):
        args[6].append((rejected_tx, "nonce_gap_unfilled: Invalid nonce"))
        return ([ok_tx], set(), True)

    async def _verdict(*_a, **_k):
        return verdict

    monkeypatch.setattr(proposer, "_process_proposal_txs", _process)
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (proposer._test_block, b"hash"))
    monkeypatch.setattr(proposer, "_run_gates_released", _verdict)

    result = await proposer._propose_block()

    assert result is False
    # Pre-gates persist (commit=False, dies with the session) + the abort
    # persist (commit=True, survives).
    commit_calls = [c for c in persist_calls if c[3] is True]
    assert len(commit_calls) == 1
    _session, persisted, _height, _commit = commit_calls[0]
    assert [tx.tx_hash for tx, _reason in persisted] == [rejected_tx.tx_hash]
    # The session was rolled back before the standalone persist — ordering
    # matters: a bare commit would flush the unsealed applied state.
    assert events.index("rollback") < events.index("persist:True")
    # Unsealed tx still requeued; rejected tx evicted.
    assert mempool.added == [ok_tx.tx_hash]
    assert rejected_tx.tx_hash in mempool.removed
