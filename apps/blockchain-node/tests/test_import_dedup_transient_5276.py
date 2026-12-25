"""Refs #5276 AUDIT-BC-IMPORT-DEDUP-TRANSIENT-1: a block whose import
failed for a passing reason — write lock, full disk, a check that could
not run, a retryable conflict — was remembered in the dedup memory for
300 s although the block is not on the node. Every peer copy of the same
block then dropped as "already imported" and the redundancy of the
validator fan-out was lost after one failure.

The fix classifies at the production site: ``ImportResult.transient``
is set where the rejection never adjudicated the block itself, and the
dedup memory keys on adjudication. Block-inherent deterministic
failures stay final — remembered, never re-validated per copy.

Producer pins drive the real import paths (the #2261 harness shape);
consumer pins drive the real ``SyncManager._import_block_deduped``
dedup memory.
"""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from aitbc_chain.base_models import Block
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_manager import ChainSyncState, SyncManager
from aitbc_chain.sync_validator import ImportResult

CHAIN = "chain-x"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture()
def sync_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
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
    return engine, factory


def _block(height: int = 1, hash: str = "0x" + "aa" * 32) -> dict[str, Any]:
    return {
        "height": height,
        "hash": hash,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": 0,
        "signature": "0x" + "11" * 65,
    }


def _lock_error() -> OperationalError:
    return OperationalError("INSERT INTO block ...", {}, sqlite3.OperationalError("database is locked"))


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)


# ------------------------------------------------------------ producer pins


def test_p1_lock_retries_exhausted_is_transient(sync_factory, monkeypatch):
    """The audit's first reproduction: a real write lock exhausts the
    bounded retry — the block was never adjudicated, so the failure must
    classify transient."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)

    def always_locked(session, block_data, transactions, skip_state_root_validation=False):
        raise _lock_error()

    monkeypatch.setattr(sync, "_append_block", always_locked)
    result = sync.import_block(_block())
    assert result.accepted is False
    assert "lock retries" in result.reason
    assert result.transient is True, "a lock-mediated failure never weighed the block — it must not be remembered"


def test_p2_integrity_check_could_not_run_is_transient(sync_factory, monkeypatch):
    """The pre-import chain.db health check failing is the local store's
    state, not the block's — transient however the check failed."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    monkeypatch.setattr("aitbc_chain.database.ensure_chain_db_healthy", lambda *a, **k: (False, "database is locked"))
    result = sync.import_block(_block())
    assert result.accepted is False
    assert "integrity check failed" in result.reason
    assert result.transient is True


def test_p3_quarantined_store_failure_is_transient(sync_factory, monkeypatch):
    """A full disk quarantines the store; when space returns the block
    must be importable from the next copy — never adjudicated."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)

    def full_disk(session, block_data, transactions, skip_state_root_validation=False):
        raise OperationalError("INSERT INTO block ...", {}, sqlite3.OperationalError("database or disk is full"))

    monkeypatch.setattr(sync, "_append_block", full_disk)
    monkeypatch.setattr("aitbc_chain.database.quarantine_chain_db_for_error", lambda *a, **k: "SQLITE_FULL — quarantined")
    result = sync.import_block(_block())
    assert result.accepted is False
    assert "quarantined" in result.reason
    assert result.transient is True


def test_p4_append_failure_of_the_block_itself_stays_final(sync_factory, monkeypatch):
    """Control: a deterministic, block-inherent apply failure — not a
    lock, not the store — fails identically on every retry and must be
    remembered: re-validating it per copy is validation-cost amplification."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)

    def inherently_broken(session, block_data, transactions, skip_state_root_validation=False):
        raise ValueError("cannot decode this block's payload")

    monkeypatch.setattr(sync, "_append_block", inherently_broken)
    result = sync.import_block(_block())
    assert result.accepted is False
    assert result.transient is False, "a block-inherent failure is final — the dedup memory is correct for it"


# ------------------------------------------------------------ consumer pins


def _bare_manager() -> SyncManager:
    """A SyncManager carrying exactly the dedup-memory state — the rest of
    the machinery (peer tracking, sources) is irrelevant to the memory."""
    mgr = object.__new__(SyncManager)
    mgr._seen_blocks = {}
    mgr._dedup_ttl = 300.0
    mgr._dedup_max_size = 1024
    mgr._island_monitor = None
    mgr._handle_block_accepted = AsyncMock(side_effect=lambda *a, **k: a[-1])
    mgr._handle_block_rejection = AsyncMock()
    return mgr


def _chain_sync_stub(results: list[ImportResult]) -> Any:
    class _Stub:
        def __init__(self):
            self.calls = 0

        def import_block(self, block_data, transactions=None, skip_state_root_validation=False):
            self.calls += 1
            return results[min(self.calls - 1, len(results) - 1)]

    return _Stub()


def _state() -> ChainSyncState:
    return ChainSyncState(chain_id=CHAIN)


def _failure(reason: str, *, transient: bool) -> ImportResult:
    return ImportResult(accepted=False, height=1, block_hash="0x" + "aa" * 32, reason=reason, transient=transient)


def _real_failure_results(sync_factory, monkeypatch) -> dict[str, ImportResult]:
    """Capture failure results as the REAL production paths build them —
    the consumer pins then chain production into the dedup memory, so a
    pre-fix run reds behaviorally (nothing classified, everything
    remembered), not on a constructor kwarg."""
    engine, factory = sync_factory
    out: dict[str, ImportResult] = {}

    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)

    def always_locked(session, block_data, transactions, skip_state_root_validation=False):
        raise _lock_error()

    monkeypatch.setattr(sync, "_append_block", always_locked)
    out["lock"] = sync.import_block(_block())
    monkeypatch.undo()

    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    monkeypatch.setattr("aitbc_chain.database.ensure_chain_db_healthy", lambda *a, **k: (False, "database is locked"))
    out["integrity"] = sync.import_block(_block())
    monkeypatch.undo()

    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)

    def full_disk(session, block_data, transactions, skip_state_root_validation=False):
        raise OperationalError("INSERT INTO block ...", {}, sqlite3.OperationalError("database or disk is full"))

    monkeypatch.setattr(sync, "_append_block", full_disk)
    monkeypatch.setattr("aitbc_chain.database.quarantine_chain_db_for_error", lambda *a, **k: "SQLITE_FULL — quarantined")
    out["quarantine"] = sync.import_block(_block())
    return out


@pytest.mark.asyncio()
async def test_p5_real_transient_failures_are_not_remembered(sync_factory, monkeypatch):
    """The audit's end-to-end shape, chained through real production:
    first copy fails for a passing reason, the cause lifts, the next copy
    of the same block must reach the importer — not die in the dedup
    memory. One leg per real production-captured failure shape."""
    failures = _real_failure_results(sync_factory, monkeypatch)
    for shape in ("lock", "integrity", "quarantine"):
        failure = failures[shape]
        assert failure.accepted is False
        mgr = _bare_manager()
        results = [failure, ImportResult(accepted=True, height=1, block_hash="0x" + "aa" * 32, reason="imported")]
        stub = _chain_sync_stub(results)
        block = _block()
        state = _state()
        await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
        await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
        assert stub.calls == 2, f"{shape}: the second copy must reach the importer once the cause is gone"


@pytest.mark.asyncio()
async def test_p6_retryable_conflict_shape_not_remembered(sync_factory, monkeypatch):
    """The phantom-marker retry path — driving it needs a committed
    conflicting block and a unique-violation cascade, so this pin covers
    the consumer memory with the verbatim production result shape. The
    producer half is pinned textually: the result must carry the flag
    exactly as the production site passes it (p1/p2/p3 cover the field
    end-to-end for the other three shapes)."""
    mgr = _bare_manager()
    results = [
        _failure("Import conflict (retryable): database is locked", transient=True),
        ImportResult(accepted=True, height=1, block_hash="0x" + "aa" * 32, reason="imported"),
    ]
    stub = _chain_sync_stub(results)
    block = _block()
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
    await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
    assert stub.calls == 2, "the retryable-conflict shape must not be remembered"


@pytest.mark.asyncio()
async def test_p7_invalid_block_still_remembered():
    """Done-when control: a repeated invalid block is still not
    re-validated for every copy."""
    mgr = _bare_manager()
    results = [
        ImportResult(accepted=False, height=1, block_hash="0x" + "aa" * 32, reason="Block signature verification failed")
    ]
    stub = _chain_sync_stub(results)
    block = _block()
    await mgr._import_block_deduped(_state(), stub, CHAIN, block, block["hash"], "gossip")
    await mgr._import_block_deduped(_state(), stub, CHAIN, block, block["hash"], "gossip")
    assert stub.calls == 1, "a final rejection must stay remembered"


@pytest.mark.asyncio()
async def test_p8_accepted_block_still_remembered():
    """Done-when control: accepted blocks still dedup — the fan-out copies
    of a good block must not double-import."""
    mgr = _bare_manager()
    results = [ImportResult(accepted=True, height=1, block_hash="0x" + "aa" * 32, reason="imported")]
    stub = _chain_sync_stub(results)
    block = _block()
    state = _state()
    state.chain_sync = stub
    await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
    await mgr._import_block_deduped(state, stub, CHAIN, block, block["hash"], "gossip")
    assert stub.calls == 1


@pytest.mark.asyncio()
async def test_p9_gap_rejection_still_transient_legacy():
    """Regression control: the pre-existing transient shapes (gap,
    divergence, state root, stale) keep their behavior — they never
    carried the flag and the legacy classification must hold."""
    mgr = _bare_manager()
    results = [
        ImportResult(
            accepted=False, height=1, block_hash="0x" + "aa" * 32, reason="Gap detected (our height: 0, received: 5)"
        ),
        ImportResult(accepted=True, height=1, block_hash="0x" + "aa" * 32, reason="imported"),
    ]
    stub = _chain_sync_stub(results)
    block = _block()
    await mgr._import_block_deduped(_state(), stub, CHAIN, block, block["hash"], "gossip")
    await mgr._import_block_deduped(_state(), stub, CHAIN, block, block["hash"], "gossip")
    assert stub.calls == 2, "gap rejections must stay unremembered"
