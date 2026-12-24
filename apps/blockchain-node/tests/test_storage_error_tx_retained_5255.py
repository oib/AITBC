"""AUDIT-BN-STORAGE-ERROR-DROPS-TX-1 (#5255) — a storage error during apply
must not cost the transaction anything.

Pre-fix the per-tx exception containment (#5164) treated every raised error
as the transaction's own fault: terminal rejection, pool eviction, gone. But
sqlite ``database is locked`` / ``disk I/O error`` say nothing about the
transaction — a momentarily busy database cost honest sends, payouts and
governance executions the whole transaction.

The fix classifies the exception: infrastructural storage errors skip the
terminal rejection entirely — the tx is simply unsealed this turn, and the
existing post-seal requeue (#4810) returns it to the pool, so a later turn
tries it again. Transaction-own errors keep the #5164 terminal semantics so
a bad tx still can't block the pool.

Harness: the real builder (`_propose_block` — real drain, real collection,
real pipeline, real commit) with only consensus networking faked; the storage
error is injected at exactly one transaction's apply via a wrapper on the
state transition — raising the genuine sqlalchemy-wrapped sqlite error the
production path would produce.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc_chain.base_models import Account, Block, Transaction, _to_ait_address
from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlmodel import Session, create_engine, select

CHAIN = "storage-error-5255"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
RECIPIENT_KEY = "0x" + "33" * 32
RECIPIENT = derive_ethereum_address(RECIPIENT_KEY)


@pytest.fixture()
def v33_era(monkeypatch):
    """The live rule era — the pipeline's storage classification is era-
    independent, but the pins run at the fleet's current rule either way."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    monkeypatch.setattr(txmeta.settings, "state_transition_v33_height", 1)
    return 33


def _run_tag() -> str:
    import uuid

    return uuid.uuid4().hex[:8]


def _keys_senders(n: int) -> tuple[list[str], list[str]]:
    keys = [f"0x{i + 1:064x}" for i in range(n)]
    return keys, [derive_ethereum_address(k) for k in keys]


def _transfer(tx_hash: str, key: str, sender: str, nonce: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {
        "from": sender,
        "to": RECIPIENT,
        "amount": 5,
        "fee": 1,
        "nonce": nonce,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    body["signature"] = sign_transaction_data(dict(body), key)
    return body


def _pending(content: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(tx_hash=content["tx_hash"], content=content, received_at=0.0, fee=1, size_bytes=200)


class _Pool:
    """Mempool double: drains like the real non-reservation drain, and records
    requeue adds — the post-seal return path this row is about."""

    def __init__(self, txs: list[SimpleNamespace]):
        self._txs = list(txs)
        self.requeued: list[str] = []
        self.evicted: list[str] = []

    def pending_tx_hashes(self, chain_id: str) -> set[str]:
        return {tx.tx_hash for tx in self._txs}

    def drain(self, max_count: int, max_bytes: int, chain_id: str | None = None, mempool_hashes_out: Any = None):
        picked = list(self._txs[:max_count])
        if mempool_hashes_out is not None:
            mempool_hashes_out.update(tx.tx_hash for tx in picked)
        self._txs = self._txs[max_count:]
        return picked

    def add(self, tx, chain_id=None, tx_hash=None):
        # the requeue passes the content dict (poa.py:_requeue_tx_list) — the
        # pool double re-wraps it into the drained-entry shape like the real
        # mempool's intake would
        self.requeued.append(tx_hash or getattr(tx, "tx_hash", None))
        if isinstance(tx, dict):
            self._txs.append(SimpleNamespace(tx_hash=tx_hash, content=tx, received_at=0.0, fee=1, size_bytes=200))
        else:
            self._txs.append(tx)
        return tx_hash

    def batch_remove(self, hashes, chain_id=None):
        self.evicted.extend(hashes)
        return len(hashes)


def _make_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _fund(engine, senders: list[str]) -> None:
    with Session(engine) as session:
        for s in senders:
            session.add(Account(chain_id=CHAIN, address=_to_ait_address(s), balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
        session.commit()


def _make_sqlalchemy_locked_error() -> SAOperationalError:
    """The exact shape SQLAlchemy produces when sqlite3 raises 'database is
    locked' inside a statement: its own OperationalError wrapping the raw
    sqlite3 one in ``.orig``."""
    orig = sqlite3.OperationalError("database is locked")
    return SAOperationalError("INSERT INTO account ...", {}, orig)


def _wire_full_builder(proposer: PoAProposer, mempool: _Pool, monkeypatch, height_box: list[int]) -> None:
    head = SimpleNamespace()
    head.timestamp = T0

    async def _early(*_a, **_k):
        return mempool

    async def _gates(*_a, **_k):
        return "ok"

    async def _broadcast(*_a, **_k):
        return True

    monkeypatch.setattr(proposer, "_passes_early_gates", _early)
    monkeypatch.setattr(proposer, "_resolve_proposal_head", lambda *_: (head, height_box[0], b"parent", 1))
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "00" * 20, 0))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates)
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: "sig")
    monkeypatch.setattr(proposer, "_broadcast_block", _broadcast)


def _scenario(tmp_path, monkeypatch, n: int):
    """Full-builder scenario with ``n`` honest funded senders. Returns
    (proposer, engine, mempool, height_box, contents) — the pin then rigs one
    transaction's apply and drives the real ``_propose_block``."""
    engine = _make_engine(tmp_path)
    keys, senders = _keys_senders(n)
    _fund(engine, senders)
    tag = _run_tag()
    contents = [_transfer(f"0x{tag}{i:056x}", keys[i], senders[i]) for i in range(n)]
    mempool = _Pool([_pending(c) for c in contents])
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=10_000_000,
        max_txs_per_block=500,
    )
    proposer = PoAProposer(config=config, session_factory=lambda: Session(engine))
    proposer._logger = MagicMock()
    height_box = [1]
    _wire_full_builder(proposer, mempool, monkeypatch, height_box)
    return proposer, engine, mempool, height_box, contents


def _rig_apply(monkeypatch, rig):
    """Wrap the real ``StateTransition.apply_transaction``: for tx_hashes in
    ``rig`` (mapping hash → exception or callable raising it) the apply raises
    instead. Everything else passes through to production code."""
    from aitbc_chain.state.state_transition import StateTransition

    real_apply = StateTransition.apply_transaction
    fired: dict[str, int] = {}

    def _raising_apply(self, session, chain_id, tx_data, tx_hash, **kwargs):
        if tx_hash in rig:
            fired[tx_hash] = fired.get(tx_hash, 0) + 1
            outcome = rig[tx_hash]
            if callable(outcome):
                if outcome(fired[tx_hash]):
                    raise outcome(fired[tx_hash])
            else:
                raise outcome
        return real_apply(self, session, chain_id, tx_data, tx_hash, **kwargs)

    monkeypatch.setattr(StateTransition, "apply_transaction", _raising_apply)
    return fired


@pytest.mark.asyncio
async def test_p1_locked_error_tx_stays_in_pool_honest_ones_seal(tmp_path, monkeypatch, v33_era):
    """done-when 1: one transaction whose apply hits sqlite 'database is
    locked' is NOT terminally rejected, NOT evicted — the honest transactions
    seal normally and the storage-hit one returns to the pool."""
    proposer, engine, mempool, height_box, contents = _scenario(tmp_path, monkeypatch, 6)
    target_hash = contents[2]["tx_hash"]
    fired = _rig_apply(monkeypatch, {target_hash: lambda count: _make_sqlalchemy_locked_error() if count == 1 else None})

    sealed = await proposer._propose_block()
    assert sealed is True
    assert fired.get(target_hash, 0) >= 1, "the rig must actually have fired — the pin is vacuous otherwise"
    with Session(engine) as session:
        rejected_rows = session.exec(
            select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.status == "rejected")
        ).all()
        blocks = session.exec(select(Block).where(Block.chain_id == CHAIN)).all()
    assert len(blocks) == 1, "the honest transactions must still seal a block"
    assert target_hash not in mempool.evicted, "the storage-hit tx must not be evicted"
    assert target_hash not in [r.tx_hash for r in rejected_rows], "no terminal rejection row may exist for it"
    assert target_hash in mempool.requeued, "the post-seal requeue must return it to the pool"


@pytest.mark.asyncio
async def test_p2_disk_io_error_same_retention(tmp_path, monkeypatch, v33_era):
    """The audit's second error class — 'disk I/O error' — must classify the
    same way."""
    from aitbc_chain.consensus.poa_tx_pipeline import _is_storage_error

    orig = sqlite3.OperationalError("disk I/O error")
    err = SAOperationalError("UPDATE account ...", {}, orig)
    assert _is_storage_error(err) is True


def test_p3_classifier_unit_matrix():
    """The classifier itself: every storage shape in, every tx-own shape out."""
    from aitbc_chain.consensus.poa_tx_pipeline import _is_storage_error

    # sqlalchemy-wrapped sqlite errors — the production arrival shape
    assert _is_storage_error(SAOperationalError("stmt", {}, sqlite3.OperationalError("database is locked"))) is True
    assert _is_storage_error(SAOperationalError("stmt", {}, sqlite3.OperationalError("disk I/O error"))) is True
    # raw sqlite3 — defensive, in case a path surfaces it unwrapped
    assert _is_storage_error(sqlite3.OperationalError("database is locked")) is True
    # re-wrapped text fallback (the poa_lifecycle precedent)
    assert _is_storage_error(RuntimeError("processing failed: database is locked")) is True
    # tx-own errors must NOT classify as storage — terminal semantics stay
    assert _is_storage_error(UnicodeEncodeError("utf-8", "", 0, 1, "surrogates not allowed")) is False
    assert _is_storage_error(ValueError("daily cap exceeded")) is False
    assert _is_storage_error(RecursionError("maximum recursion depth exceeded")) is False
    # an integrity error is the transaction's own (constraint violation) — not storage
    from sqlalchemy.exc import IntegrityError

    assert _is_storage_error(IntegrityError("stmt", {}, sqlite3.IntegrityError("UNIQUE constraint failed"))) is False


@pytest.mark.asyncio
async def test_p4_tx_own_error_still_terminal_and_evicted(tmp_path, monkeypatch, v33_era):
    """done-when 2: the #5164 semantics must not weaken — a transaction whose
    apply raises its OWN error (the #5248 unencodable-text class) is still
    terminally rejected and evicted, so a bad tx can't block the pool."""
    proposer, engine, mempool, height_box, contents = _scenario(tmp_path, monkeypatch, 4)
    target_hash = contents[1]["tx_hash"]
    _rig_apply(monkeypatch, {target_hash: UnicodeEncodeError("utf-8", "", 0, 1, "surrogates not allowed")})

    sealed = await proposer._propose_block()
    assert sealed is True
    assert target_hash in mempool.evicted, "the tx-own failure must still be evicted — pool protection unchanged"
    assert target_hash not in mempool.requeued, "and never requeued"


@pytest.mark.asyncio
async def test_p5_next_turn_retries_and_processes(tmp_path, monkeypatch, v33_era):
    """done-when 1 second half: 'tried again on a later turn' — after the
    storage error clears, the very same transaction processes into the next
    block."""
    proposer, engine, mempool, height_box, contents = _scenario(tmp_path, monkeypatch, 4)
    target_hash = contents[2]["tx_hash"]
    _rig_apply(monkeypatch, {target_hash: lambda count: _make_sqlalchemy_locked_error() if count == 1 else None})

    # turn 1 — the storage error hits once, honest txs seal, the target requeues
    sealed1 = await proposer._propose_block()
    assert sealed1 is True
    assert target_hash in mempool.requeued

    # turn 2 — the pool now holds only the requeued target; the rig is spent
    # (it fired once), so the same transaction must process into the next block
    height_box[0] = 2
    sealed2 = await proposer._propose_block()
    assert sealed2 is True
    with Session(engine) as session:
        rows = session.exec(select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == target_hash)).all()
    assert rows, "the retried transaction must land in the second block"
    assert rows[0].status == "confirmed"
    assert rows[0].block_height == 2
