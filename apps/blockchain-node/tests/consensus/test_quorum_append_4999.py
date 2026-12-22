"""#4999 — strict quorum-candidate recovery append seam.

Scratch-SQLite pins for ``BlockImportMixin.append_quorum_candidate`` and the
``SyncManager.append_quorum_candidate`` serialization seam: tip-position
strictness, exact-duplicate/consumed-height reconciliation without append,
lock-error escape with a fresh session on retry, and proof-denied fail-closed
behavior that never touches the ordinary peer-import path.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Block
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_block_import import QuorumAppendResult
from aitbc_chain.sync_validator import ImportResult, ProposerSignatureValidator
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

CHAIN = "test-chain-4999-append"
PROPOSER = "0xproposer4999"


def h(ch: str) -> str:
    return "0x" + ch * 32


HEAD_HASH = h("aa")
CANDIDATE_HASH = h("bb")
RIVAL_HASH = h("cc")


def make_envelope(**overrides):
    envelope = {
        "chain_id": CHAIN,
        "height": 101,
        "hash": CANDIDATE_HASH,
        "parent_hash": HEAD_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": PROPOSER,
        "signature": "",
        "block_metadata": "",
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    envelope.update(overrides)
    return envelope


def add_block(engine, height: int, hash_: str, parent: str = "") -> None:
    with Session(engine) as s:
        s.add(
            Block(
                chain_id=CHAIN,
                height=height,
                hash=hash_,
                parent_hash=parent or h("00"),
                proposer=PROPOSER,
                timestamp=datetime.now(UTC),
                tx_count=0,
            )
        )
        s.commit()


@pytest.fixture(scope="module")
def schema_db(tmp_path_factory):
    """Build the 35-table schema once per module — on this host's btrfs the
    DDL costs ~15s, so per-test fixtures copy the empty file instead."""
    path = tmp_path_factory.mktemp("schema") / "template.db"
    engine = create_engine(f"sqlite:///{path}")
    chain_metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.fixture
def chain_sync(tmp_path, schema_db):
    import shutil

    db_path = tmp_path / "chain.db"
    shutil.copy(schema_db, db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    add_block(engine, 100, HEAD_HASH)
    cs = ChainSync(
        session_factory=lambda: Session(engine),
        chain_id=CHAIN,
        validator=ProposerSignatureValidator([PROPOSER]),
    )
    yield cs, engine
    engine.dispose()


@pytest.fixture
def proof_ok(chain_sync, monkeypatch):
    """Bypass the quorum-proof-configuration gate for seam tests that pin
    tip-position and durability behavior — the gate itself has dedicated pins
    below and must not mask them."""
    cs, _ = chain_sync
    monkeypatch.setattr(cs, "_quorum_proof_effectively_configured", lambda *a, **k: True)
    return cs


@pytest.fixture
def append_spy(chain_sync, proof_ok, monkeypatch):
    """Spy replacing ``_append_block``; also records any ordinary import_block use."""
    cs, _ = chain_sync
    calls = []

    def spy(session, block_data, transactions, skip_state_root_validation=False, **kwargs):
        calls.append(
            {
                "session": session,
                "block_data": block_data,
                "transactions": transactions,
                "skip_state_root_validation": skip_state_root_validation,
            }
        )
        return ImportResult(accepted=True, height=block_data["height"], block_hash=block_data["hash"], reason="ok")

    monkeypatch.setattr(cs, "_append_block", spy)
    import_calls = []

    def import_spy(*args, **kwargs):
        import_calls.append((args, kwargs))
        return ImportResult(accepted=False, height=-1, block_hash="", reason="import must not be used")

    monkeypatch.setattr(cs, "import_block", import_spy)
    return calls, import_calls


# ---------- tip-position strictness ----------


def test_next_tip_candidate_commits(chain_sync, append_spy):
    cs, _ = chain_sync
    calls, import_calls = append_spy
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "committed"
    assert len(calls) == 1
    assert calls[0]["transactions"] == []
    assert calls[0]["skip_state_root_validation"] is False
    assert import_calls == []


def test_moved_parent_is_held_and_never_appends(chain_sync, append_spy):
    cs, _ = chain_sync
    calls, _ = append_spy
    result = cs.append_quorum_candidate(make_envelope(parent_hash=h("99")))
    assert result.status == "held"
    assert "not the current tip" in result.reason
    assert calls == []


def test_gap_height_is_held_and_never_appends(chain_sync, append_spy):
    cs, _ = chain_sync
    calls, _ = append_spy
    result = cs.append_quorum_candidate(make_envelope(height=105, parent_hash=h("99")))
    assert result.status == "held"
    assert "not the next tip height" in result.reason
    assert calls == []


def test_no_canonical_head_is_held(chain_sync, append_spy):
    cs, engine = chain_sync
    calls, _ = append_spy
    from sqlmodel import select as _select

    with Session(engine) as s:
        for row in s.exec(_select(Block)).all():
            s.delete(row)
        s.commit()
    result = cs.append_quorum_candidate(make_envelope(height=0, parent_hash="0x00"))
    assert result.status == "held"
    assert "genesis" in result.reason
    assert calls == []


# ---------- duplicate / consumed-height reconciliation ----------


def test_exact_duplicate_returns_already_sealed_without_append(chain_sync, append_spy):
    cs, engine = chain_sync
    calls, _ = append_spy
    add_block(engine, 101, CANDIDATE_HASH, parent=HEAD_HASH)
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "already_sealed"
    assert calls == []


def test_consumed_rival_height_returns_height_resolved_without_append(chain_sync, append_spy):
    cs, engine = chain_sync
    calls, _ = append_spy
    add_block(engine, 101, RIVAL_HASH, parent=HEAD_HASH)
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "height_resolved"
    assert calls == []


def test_missing_row_at_consumed_height_is_held(chain_sync, append_spy):
    cs, engine = chain_sync
    calls, _ = append_spy
    # head moves to 102 without a row at 101 — a gap the append must not paper over
    add_block(engine, 102, h("dd"), parent=h("aa"))
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "held"
    assert "no canonical row" in result.reason
    assert calls == []


# ---------- append outcome mapping ----------


def test_rejected_append_maps_to_held(chain_sync, proof_ok, monkeypatch):
    cs, _ = chain_sync

    def rejecting(session, block_data, transactions, skip_state_root_validation=False, **kwargs):
        return ImportResult(
            accepted=False, height=block_data["height"], block_hash=block_data["hash"], reason="state root mismatch"
        )

    monkeypatch.setattr(cs, "_append_block", rejecting)
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "held"
    assert "state root mismatch" in result.reason


def test_non_lock_append_exception_maps_to_held(chain_sync, proof_ok, monkeypatch):
    cs, _ = chain_sync

    def exploding(session, block_data, transactions, skip_state_root_validation=False, **kwargs):
        raise RuntimeError("replay mismatch")

    monkeypatch.setattr(cs, "_append_block", exploding)
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "held"
    # the reason/log carry the exception TYPE only — never raw sqlite text or parameters
    assert "RuntimeError" in result.reason
    assert "replay mismatch" not in result.reason


# ---------- lock-error escape and fresh-session retry ----------


def test_sqlite_lock_error_escapes_and_retry_runs_on_a_fresh_session(chain_sync, proof_ok, monkeypatch):
    cs, engine = chain_sync
    sessions = []

    class LockedOnce:
        def __init__(self):
            self.attempts = 0

        def __call__(self, session, block_data, transactions, skip_state_root_validation=False, **kwargs):
            sessions.append(session)
            self.attempts += 1
            if self.attempts == 1:
                raise OperationalError("database is locked", params=None, orig=Exception("database is locked"))
            return ImportResult(accepted=True, height=block_data["height"], block_hash=block_data["hash"], reason="ok")

    stub = LockedOnce()
    monkeypatch.setattr(cs, "_append_block", stub)
    with pytest.raises(Exception) as excinfo:
        cs.append_quorum_candidate(make_envelope())
    assert "database is locked" in str(excinfo.value)
    # retry: same envelope, fresh session, commits
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "committed"
    assert len(sessions) == 2
    assert sessions[0] is not sessions[1]


def test_real_write_lock_makes_begin_immediate_fail_fast(tmp_path, monkeypatch, schema_db):
    """A genuinely locked sqlite store: BEGIN IMMEDIATE raises before any head
    read; the error escapes rather than being swallowed into a retry loop."""
    import sqlite3 as stdlib_sqlite3

    import shutil

    db_path = tmp_path / "chain.db"
    shutil.copy(schema_db, db_path)
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 0.05})
    add_block(engine, 100, HEAD_HASH)
    cs = ChainSync(
        session_factory=lambda: Session(engine),
        chain_id=CHAIN,
        validator=ProposerSignatureValidator([PROPOSER]),
    )
    monkeypatch.setattr(cs, "_quorum_proof_effectively_configured", lambda *a, **k: True)
    appended = []
    monkeypatch.setattr(
        cs,
        "_append_block",
        lambda *a, **k: appended.append(1) or ImportResult(accepted=True, height=101, block_hash=CANDIDATE_HASH, reason="ok"),
    )

    # hold an exclusive write lock from a raw connection
    locker = stdlib_sqlite3.connect(str(db_path), timeout=5)
    locker.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(Exception) as excinfo:
            cs.append_quorum_candidate(make_envelope())
        assert "database is locked" in str(excinfo.value)
        assert time.monotonic() - started < 5  # failed fast, no retry storm
        assert appended == []
    finally:
        locker.rollback()
        locker.close()
    # lock released: the retry on a fresh session goes through
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "committed"
    assert appended == [1]
    engine.dispose()


# ---------- proof enforcement ----------


def test_untrusted_proposer_never_appends_and_import_never_called(chain_sync, append_spy):
    cs, _ = chain_sync
    calls, import_calls = append_spy
    result = cs.append_quorum_candidate(make_envelope(proposer="0xevil"))
    assert result.status == "held"
    assert "signature validation failed" in result.reason
    assert calls == []
    assert import_calls == []


def test_signature_verification_disabled_fails_closed(chain_sync, append_spy, monkeypatch):
    from aitbc_chain.config import settings

    cs, _ = chain_sync
    calls, _ = append_spy
    monkeypatch.setattr(settings, "bridge_block_signature_required", False)
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "held"
    assert "bridge_block_signature_required" in result.reason
    assert calls == []


def test_v20_tx_list_mismatch_rejected_by_the_real_append_route(chain_sync, proof_ok):
    """#4999: no duplicate hash recompute lives in the recovery entrypoint —
    the normal append route's own ``_verify_signed_tx_list_hash`` (v20+)
    rejects a delivered tx list that does not reproduce the signed hash.
    This pin drives the REAL ``_append_block`` — nothing is stubbed below
    the entrypoint — so the check pinned here is the production one."""
    cs, _ = chain_sync
    envelope = make_envelope(block_metadata=json.dumps({"state_transition_version": 20}))
    # CANDIDATE_HASH cannot reproduce over the envelope's (empty) tx list
    result = cs.append_quorum_candidate(envelope)
    assert result.status == "held"
    assert "tx_list_hash_mismatch" in result.reason


def test_quorum_proof_gate_refuses_when_nothing_configured(chain_sync):
    """Default test configuration: no strict certificate era, no validator
    set — every proof check would be a no-op, so recovery must refuse even
    though trusted-proposer signature validation itself passes."""
    cs, _ = chain_sync
    assert cs._quorum_proof_effectively_configured(make_envelope(), 101) is False
    result = cs.append_quorum_candidate(make_envelope())
    assert result.status == "held"
    assert "no quorum proof" in result.reason


def test_quorum_proof_gate_accepts_strict_era_certificate(chain_sync, monkeypatch):
    from aitbc_chain.config import settings

    cs, _ = chain_sync
    monkeypatch.setattr(settings, "pbft_certificate_strict_height", 1)
    envelope = make_envelope(block_metadata=json.dumps({"pbft_certificate": [{"sig": "x"}]}))
    assert cs._quorum_proof_effectively_configured(envelope, 101) is True
    # no certificate in metadata -> still closed
    assert cs._quorum_proof_effectively_configured(make_envelope(), 101) is False
    # pre-threshold height -> closed
    assert cs._quorum_proof_effectively_configured(envelope, 0) is False


def test_quorum_proof_gate_accepts_configured_multivalidator(chain_sync, monkeypatch):
    from aitbc_chain.config import settings

    cs, _ = chain_sync
    monkeypatch.setattr(
        settings,
        "validator_set",
        json.dumps([{"address": PROPOSER}, {"address": "0xother1"}, {"address": "0xother2"}]),
    )
    monkeypatch.setattr(settings, "multi_validator_min_attestations", 1)
    assert cs._quorum_proof_effectively_configured(make_envelope(), 101) is True
    monkeypatch.setattr(settings, "multi_validator_min_attestations", 0)
    assert cs._quorum_proof_effectively_configured(make_envelope(), 101) is False


def test_result_type_is_frozen_dataclass():
    r = QuorumAppendResult(status="held", reason="x")
    assert r.status == "held" and r.reason == "x"
    import dataclasses

    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = "committed"  # frozen


# ---------- sync manager seam ----------


def test_sync_manager_held_without_chain_state():
    from aitbc_chain.sync_manager import SyncManager

    manager = SyncManager.__new__(SyncManager)
    manager._chain_states = {}
    result = asyncio.run(manager.append_quorum_candidate(CHAIN, make_envelope()))
    assert result.status == "held"
    assert "no chain sync state" in result.reason


def test_sync_manager_serializes_through_chain_lock(chain_sync, proof_ok):
    from aitbc_chain.sync_manager import ChainSyncState, SyncManager

    cs, _ = chain_sync
    manager = SyncManager.__new__(SyncManager)
    state = ChainSyncState(chain_id=CHAIN)
    state.chain_sync = cs
    manager._chain_states = {CHAIN: state}

    async def run():
        # hold the lock: the append must wait for it rather than bypass it
        async with state.lock:
            waiter = asyncio.create_task(manager.append_quorum_candidate(CHAIN, make_envelope()))
            await asyncio.sleep(0.2)
            assert not waiter.done()  # serialized behind the held lock
        return await waiter

    result = asyncio.run(run())
    assert result.status in {"committed", "held"}  # real _append_block outcome irrelevant here
    assert isinstance(result, QuorumAppendResult)


def test_sync_manager_cancellation_keeps_lock_until_append_finishes(chain_sync, proof_ok, monkeypatch):
    from aitbc_chain.sync_manager import ChainSyncState, SyncManager

    cs, _ = chain_sync
    import threading

    release = threading.Event()
    entered = threading.Event()

    def slow_append(session, block_data, transactions, skip_state_root_validation=False, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return ImportResult(accepted=True, height=block_data["height"], block_hash=block_data["hash"], reason="ok")

    monkeypatch.setattr(cs, "_append_block", slow_append)
    manager = SyncManager.__new__(SyncManager)
    state = ChainSyncState(chain_id=CHAIN)
    state.chain_sync = cs
    manager._chain_states = {CHAIN: state}

    async def run():
        task = asyncio.create_task(manager.append_quorum_candidate(CHAIN, make_envelope()))
        while not entered.is_set():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # the append thread is still running inside the shielded region —
        # the chain lock must NOT have been released underneath it
        assert state.lock.locked()
        release.set()
        for _ in range(200):
            if not state.lock.locked():
                break
            await asyncio.sleep(0.02)
        assert not state.lock.locked()

    asyncio.run(run())


def test_real_append_integration_commits_and_mutates_state(chain_sync, proof_ok):
    """End-to-end: nothing stubbed below the entrypoint — the real
    ``_append_block`` runs against scratch sqlite, the block row lands, and
    a second append of the same envelope reconciles as already_sealed."""
    from sqlmodel import select as _select

    cs, engine = chain_sync
    envelope = make_envelope()
    # v1-era empty block: the hash binds empty roots over an empty tx list —
    # computed with the canonical formula exactly like the proposer would
    ts = envelope["timestamp"]
    from aitbc_chain.consensus.block_hash import compute_block_hash

    envelope["hash"] = compute_block_hash(CHAIN, 101, HEAD_HASH, ts, [], PROPOSER, "", "", "")
    result = cs.append_quorum_candidate(envelope)
    assert result.status == "committed", result.reason
    with Session(engine) as s:
        row = s.exec(_select(Block).where(Block.chain_id == CHAIN, Block.height == 101)).first()
        assert row is not None
        assert row.hash == envelope["hash"]
        assert row.parent_hash == HEAD_HASH
    # exact same envelope again: recognized as durable, no duplicate apply
    again = cs.append_quorum_candidate(envelope)
    assert again.status == "already_sealed"
    with Session(engine) as s:
        rows = s.exec(_select(Block).where(Block.chain_id == CHAIN, Block.height == 101)).all()
        assert len(rows) == 1


# ---------- real nonempty append: signed transfer through the real state transition ----------


def test_real_nonempty_append_applies_signed_transfer_once(chain_sync, proof_ok):
    """End-to-end with a real signed TRANSFER: nothing stubbed below the
    entrypoint except the quorum-proof-configuration gate (PROOF-STUB
    BOUNDARY: ``proof_ok`` bypasses ``_quorum_proof_effectively_configured``
    — proposer-signature verification itself runs for real via the fixture
    validator, which accepts the test proposer without crypto because this
    seam pins state-transition correctness, not signature schemes).

    Asserts the transfer applies exactly once (balance + nonce), the
    Transaction row is stored once under the ORIGINAL hash, the block row
    carries the envelope hash, and an unrelated mempool admission is not
    consumed by the recovery append."""
    from aitbc.utils import DEFAULT_TX_FEE_UNITS
    from aitbc_chain.base_models import Account
    from aitbc_chain.base_models import Transaction as ChainTransaction
    from aitbc_chain.consensus.block_hash import compute_block_hash
    from aitbc_chain.mempool import get_mempool
    from aitbc_chain.rpc.utils import sign_transaction_data
    from aitbc.crypto.crypto import derive_ethereum_address
    from sqlmodel import select as _select

    cs, engine = chain_sync

    key_a = "0x" + "11" * 32
    addr_a = derive_ethereum_address(key_a)
    addr_b = derive_ethereum_address("0x" + "33" * 32)

    with Session(engine) as s:
        s.add(Account(chain_id=CHAIN, address=addr_a, balance=10**9, nonce=0))
        s.commit()

    tx_hash = "0x" + "5e" * 32
    tx = {
        "from": addr_a,
        "to": addr_b,
        "amount": 5000,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": 0,
        "payload": {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, key_a)

    # unrelated mempool admission — must survive the recovery append
    mempool = get_mempool()
    unrelated_tx = dict(tx)
    unrelated_hash = "0x" + "7a" * 32
    unrelated_tx["tx_hash"] = unrelated_hash
    unrelated_tx["nonce"] = 1
    unrelated_tx["signature"] = sign_transaction_data(unrelated_tx, key_a)
    mempool.add(unrelated_tx, CHAIN, tx_hash=unrelated_hash)
    try:
        # v2-era metadata: recipient accounts auto-create on first credit
        # from block_version >= 2 (v0.25.5); v1 keeps the original account set.
        envelope = make_envelope(transactions=[tx], tx_count=1, block_metadata=json.dumps({"state_transition_version": 2}))
        envelope["hash"] = compute_block_hash(CHAIN, 101, HEAD_HASH, envelope["timestamp"], [tx_hash], PROPOSER, "", "", "")
        result = cs.append_quorum_candidate(envelope)
        assert result.status == "committed", result.reason

        with Session(engine) as s:
            sender = s.exec(_select(Account).where(Account.chain_id == CHAIN, Account.address == addr_a)).first()
            assert sender is not None
            assert sender.balance == 10**9 - 5000 - DEFAULT_TX_FEE_UNITS
            assert sender.nonce == 1
            recipient = s.exec(_select(Account).where(Account.chain_id == CHAIN, Account.address == addr_b)).first()
            assert recipient is not None
            assert recipient.balance == 5000
            rows = s.exec(
                _select(ChainTransaction).where(ChainTransaction.chain_id == CHAIN, ChainTransaction.tx_hash == tx_hash)
            ).all()
            assert len(rows) == 1  # applied exactly once, under the original hash
            assert rows[0].status == "confirmed"
            block_row = s.exec(_select(Block).where(Block.chain_id == CHAIN, Block.height == 101)).first()
            assert block_row.hash == envelope["hash"]

        # the unrelated admission is still pooled — recovery consumed nothing else
        assert unrelated_hash in mempool.pending_tx_hashes(CHAIN)
    finally:
        mempool.remove(unrelated_hash, CHAIN)
        mempool.remove(tx_hash, CHAIN)


# ---------- #4999 rejected BRIDGE_LOCK: quorum-recovery close-out side effect ----------


LOCK_TX_HASH = "0x" + "42" * 32
LOCK_REASON = "apply-rejected-insufficient-escrow"


def _lock_rejection_envelope(**overrides):
    metadata = {
        "rejected_txs": [
            {
                "tx_hash": LOCK_TX_HASH,
                "sender": "0x" + "77" * 20,
                "nonce": 3,
                "type": "BRIDGE_LOCK",
                "reason": LOCK_REASON,
            }
        ]
    }
    envelope = make_envelope(block_metadata=json.dumps(metadata))
    envelope.update(overrides)
    from aitbc_chain.consensus.block_hash import compute_block_hash

    envelope["hash"] = compute_block_hash(CHAIN, 101, HEAD_HASH, envelope["timestamp"], [], PROPOSER, "", "", "")
    return envelope


def _seed_pending_transfer(engine, *, status="pending"):
    from aitbc_chain.base_models_aux import CrossChainTransfer

    with Session(engine) as s:
        s.add(
            CrossChainTransfer(
                transfer_id=LOCK_TX_HASH,
                source_chain=CHAIN,
                target_chain="target-chain",
                sender="0x" + "77" * 20,
                recipient="0x" + "88" * 20,
                amount=1000,
                status=status,
            )
        )
        s.commit()


def test_quorum_recovery_closes_pending_bridge_lock_transfer(chain_sync, proof_ok):
    """The recovered block reproduces the proposer-side #2251 side effect:
    the rejected BRIDGE_LOCK's node-local pending transfer closes ``failed``
    in the same atomic commit, and the rejection metadata preserves the exact
    proposer reason."""
    from aitbc_chain.base_models import Transaction as ChainTransaction
    from aitbc_chain.base_models_aux import CrossChainTransfer
    from sqlmodel import select as _select

    cs, engine = chain_sync
    _seed_pending_transfer(engine)

    result = cs.append_quorum_candidate(_lock_rejection_envelope())
    assert result.status == "committed", result.reason

    with Session(engine) as s:
        transfer = s.exec(_select(CrossChainTransfer).where(CrossChainTransfer.transfer_id == LOCK_TX_HASH)).one()
        assert transfer.status == "failed"
        rows = s.exec(
            _select(ChainTransaction).where(ChainTransaction.chain_id == CHAIN, ChainTransaction.tx_hash == LOCK_TX_HASH)
        ).all()
        assert len(rows) == 1
        assert rows[0].status == "rejected"
        assert LOCK_REASON in rows[0].tx_metadata
        assert rows[0].type == "BRIDGE_LOCK"


def test_ordinary_import_rejection_persistence_does_not_close_transfer(chain_sync):
    """Negative control: the ordinary-import rejection shape (no
    ``close_pending_locks``) leaves the pending transfer untouched — only the
    quorum-recovery path reproduces the proposer's close-out."""
    from aitbc_chain.base_models_aux import CrossChainTransfer
    from sqlmodel import select as _select

    cs, engine = chain_sync
    _seed_pending_transfer(engine)
    block_data = _lock_rejection_envelope()

    with Session(engine) as s:
        cs._persist_import_rejections(s, block_data)  # ordinary call shape — no close flag
        transfer = s.exec(_select(CrossChainTransfer).where(CrossChainTransfer.transfer_id == LOCK_TX_HASH)).one()
        assert transfer.status == "pending"
        s.rollback()

    with Session(engine) as s:
        cs._persist_import_rejections(s, block_data, close_pending_locks=True)
        transfer = s.exec(_select(CrossChainTransfer).where(CrossChainTransfer.transfer_id == LOCK_TX_HASH)).one()
        assert transfer.status == "failed"
        s.rollback()


def test_confirmed_lock_row_is_never_rejected_nor_closed(chain_sync):
    """A row already ``confirmed`` beats the rejection: neither its status nor
    the transfer changes, on either call shape."""
    from aitbc_chain.base_models import Transaction as ChainTransaction
    from aitbc_chain.base_models_aux import CrossChainTransfer
    from sqlmodel import select as _select

    cs, engine = chain_sync
    _seed_pending_transfer(engine)
    with Session(engine) as s:
        s.add(
            ChainTransaction(
                chain_id=CHAIN,
                tx_hash=LOCK_TX_HASH,
                sender="0x" + "77" * 20,
                recipient="",
                payload={},
                nonce=3,
                value=0,
                fee=0,
                type="BRIDGE_LOCK",
                status="confirmed",
                block_height=55,
                tx_metadata="sealed earlier",
            )
        )
        s.commit()

    block_data = _lock_rejection_envelope()
    with Session(engine) as s:
        cs._persist_import_rejections(s, block_data, close_pending_locks=True)
        row = s.exec(
            _select(ChainTransaction).where(ChainTransaction.chain_id == CHAIN, ChainTransaction.tx_hash == LOCK_TX_HASH)
        ).one()
        assert row.status == "confirmed"
        assert row.tx_metadata == "sealed earlier"
        transfer = s.exec(_select(CrossChainTransfer).where(CrossChainTransfer.transfer_id == LOCK_TX_HASH)).one()
        assert transfer.status == "pending"
        s.rollback()
