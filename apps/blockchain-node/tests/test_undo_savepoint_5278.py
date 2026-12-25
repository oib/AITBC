"""Refs #5278 AUDIT-BN-UNDO-JOURNAL-SAVEPOINT-1: since #5247 a block that
contains a transaction could no longer be undone — the undo journal marked
itself unusable at the first SAVEPOINT release, because SQLAlchemy fires
after_commit/after_rollback for savepoint-level transactions too, and every
applied transaction releases its savepoint. A node on the losing branch of
a split stayed there until someone resynced it by hand.

The fix discriminates: only the OUTERMOST transaction ending is a real
capture boundary (``in_nested_transaction()`` is still true during a
savepoint event). Savepoint rollbacks leave phantom entries whose
before-images are continuous with the reality chain — benign in reverse
replay, pinned here rather than assumed.

Harness discipline per #5247: the pins drive the REAL builder
(``_propose_block`` — real mempool drain, real sequential pipeline with
its savepoints, real commit), then the real undo machinery.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc_chain.base_models import Account, Block, _to_ait_address
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.block_deltas import _revert_block, journal_status
from sqlmodel import Session, create_engine, select

CHAIN = "undo-savepoint-5278"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
RECIPIENT_KEY = "0x" + "33" * 32
RECIPIENT = derive_ethereum_address(RECIPIENT_KEY)

SENDER_KEY = "0x" + "11" * 32
SENDER = derive_ethereum_address(SENDER_KEY)


@pytest.fixture()
def rule_era(monkeypatch):
    """The live rule era — v39 arms the per-tx savepoint path the regression
    rides on."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    monkeypatch.setattr(txmeta.settings, "state_transition_v39_height", 1)


def _transfer(tx_hash: str, key: str, sender: str, amount: int = 5, nonce: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {
        "from": sender,
        "to": RECIPIENT,
        "amount": amount,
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
    def __init__(self, txs: list[SimpleNamespace]):
        self._txs = list(txs)

    def pending_tx_hashes(self, chain_id: str) -> set[str]:
        return {tx.tx_hash for tx in self._txs}

    def drain(self, max_count: int, max_bytes: int, chain_id: str | None = None, mempool_hashes_out: Any = None):
        picked = self._txs[:max_count]
        if mempool_hashes_out is not None:
            mempool_hashes_out.update(tx.tx_hash for tx in picked)
        return picked

    def batch_remove(self, hashes, chain_id=None):
        return len(hashes)


def _make_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _wire_builder(proposer: PoAProposer, mempool: _Pool, monkeypatch) -> None:
    """Real machinery end to end — collection, sequential pipeline with its
    savepoints, assembly, commit. Faked: consensus networking only."""
    head = SimpleNamespace()
    head.timestamp = T0

    async def _early(*_a, **_k):
        return mempool

    async def _gates(*_a, **_k):
        return "ok"

    async def _broadcast(*_a, **_k):
        return True

    monkeypatch.setattr(proposer, "_passes_early_gates", _early)
    monkeypatch.setattr(proposer, "_resolve_proposal_head", lambda *_: (head, 1, b"parent", 1))
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "00" * 20, 0))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates)
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: "sig")
    monkeypatch.setattr(proposer, "_broadcast_block", _broadcast)


def _build_with_pool(tmp_path, monkeypatch, contents: list[dict[str, Any]]):
    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
        session.commit()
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
    _wire_builder(proposer, mempool, monkeypatch)
    return proposer, engine


def _balances(engine) -> tuple[int, int]:
    with Session(engine) as session:
        sender = session.exec(
            select(Account).where(Account.chain_id == CHAIN).where(Account.address == _to_ait_address(SENDER))
        ).one()
        recipient = session.exec(
            select(Account).where(Account.chain_id == CHAIN).where(Account.address == _to_ait_address(RECIPIENT))
        ).one()
    return sender.balance, recipient.balance


@pytest.mark.asyncio
async def test_p1_block_with_transfer_is_undoable(tmp_path, monkeypatch, rule_era):
    """The audit's core repro, done-when 1: save a block WITH a transaction
    through the real builder, then undo it — the journal must be complete
    and the balances must return to the pre-block state."""
    tx = _transfer("0x" + "ab" * 32, SENDER_KEY, SENDER)
    proposer, engine = _build_with_pool(tmp_path, monkeypatch, [tx])
    sealed = await proposer._propose_block()
    assert sealed is True
    before_sender, before_recipient = 10**9, 0
    mid_sender, mid_recipient = _balances(engine)
    assert (mid_sender, mid_recipient) != (before_sender, before_recipient), "the transfer must have applied"

    with Session(engine) as session:
        status = journal_status(session, CHAIN, 1)
    assert status == "complete", (
        f"journal must be complete for a transaction-bearing block — pre-fix the first savepoint "
        f"release killed it (got {status!r}); that state strands a node on the losing branch"
    )

    with Session(engine) as session:
        _revert_block(session, CHAIN, 1)
        session.commit()
    assert _balances(engine) == (before_sender, before_recipient), "undo must restore the pre-block balances"


@pytest.mark.asyncio
async def test_p2_failed_tx_next_to_good_one_keeps_undo(tmp_path, monkeypatch, rule_era):
    """done-when 2: a transaction that fails while being applied (its
    savepoint ROLLS BACK) next to a good one must not switch the undo off
    either — the older, pre-#5247 instance of the same fault. The phantom
    entries of the rolled-back transaction ride the reverse replay as
    no-ops by construction."""
    good = _transfer("0x" + "cd" * 32, SENDER_KEY, SENDER, nonce=0)
    # same sender, same nonce, impossible pair: the second one fails in apply
    bad = _transfer("0x" + "ef" * 32, SENDER_KEY, SENDER, amount=999, nonce=0)
    proposer, engine = _build_with_pool(tmp_path, monkeypatch, [good, bad])
    sealed = await proposer._propose_block()
    assert sealed is True

    with Session(engine) as session:
        status = journal_status(session, CHAIN, 1)
    assert status == "complete", f"a failed transaction's savepoint rollback must not kill the journal (got {status!r})"

    with Session(engine) as session:
        _revert_block(session, CHAIN, 1)
        session.commit()
    assert _balances(engine) == (10**9, 0), "undo must restore pre-block balances exactly — phantom entries as no-ops"


def test_p3_real_outer_commit_still_marks_incomplete(tmp_path):
    """done-when 3 — the protection must stay: a genuine end of the outer
    database transaction before the journal is saved still marks it
    unusable. Only the savepoint events are filtered."""
    from aitbc_chain.state.block_deltas import BlockDeltaJournal

    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        journal = BlockDeltaJournal.attach(session, CHAIN, 7)
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=1, nonce=0))
        session.flush()
        session.commit()  # the real outer boundary, journal never persisted
        assert journal._incomplete is True, "a genuine outer commit before persist must still kill the journal"


@pytest.mark.asyncio
async def test_p4_imported_block_with_transfer_is_undoable(tmp_path, monkeypatch, rule_era):
    """done-when 1's importer half: a transaction-bearing block imported
    through the real ChainSync machinery must carry a complete journal and
    undo cleanly. Runs under stamped rule version 39 — pre-#5297 this pin
    silently ran at version 1 (no stamp below the v8 height), where no
    per-transaction savepoint is ever opened and the regression cannot
    fire; it passed pre- AND post-fix, which is how the importer half of
    the audit went un-pinned until the auditor supplied the shape."""
    from aitbc_chain.sync import ChainSync
    from contextlib import contextmanager

    engine = _make_engine(tmp_path)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
        session.add(
            Block(
                chain_id=CHAIN,
                height=0,
                hash="0x" + "00" * 32,
                parent_hash="0x00",
                proposer="genesis",
                timestamp=T0,
                tx_count=0,
            )
        )
        session.commit()

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    tx = _transfer("0x" + "ab" * 32, SENDER_KEY, SENDER)
    block = {
        "height": 1,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": 1,
        "transactions": [tx],
        "signature": "0x" + "11" * 65,
        # #5297 (the auditor's repro shape): the import must run under the
        # live rule era, not version 1. Below the v8 height the version comes
        # from the block's stamp — without one the import fell back to v1,
        # and pre-v22 apply_transaction_guarded opens no per-transaction
        # savepoint at all, so the regression could not fire. From v20 on a
        # placeholder hash is refused as tx_list_hash_mismatch, so the block
        # carries its real hash.
        "block_metadata": '{"state_transition_version": 39}',
    }
    block["hash"] = compute_block_hash(
        CHAIN,
        1,
        block["parent_hash"],
        str(block["timestamp"]),
        [tx["tx_hash"]],
        block["proposer"],
        "",
        "",
        "",
    )
    result = sync.import_block(block, transactions=[tx])
    assert result.accepted is True, f"import must land: {result.reason}"
    assert _balances(engine) != (10**9, 0), "the transfer must have applied"

    with Session(engine) as session:
        status = journal_status(session, CHAIN, 1)
    assert status == "complete", f"imported transaction-bearing block must be undoable (got {status!r})"

    with Session(engine) as session:
        _revert_block(session, CHAIN, 1)
        session.commit()
    assert _balances(engine) == (10**9, 0), "undo of the imported block must restore pre-block balances"
