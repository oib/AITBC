"""#4986 — DRILL2-CONSENSUS-STALL-SQLITE-LOCK-1 proposal-iteration retry.

Observed live on the drill2 #4982 rehearsal (stall 1, height 488, ~17:01–17:06):
every validator's proposal turn collected 3/3 attestations and then died at
``_commit_and_record_block`` on ``sqlite3.OperationalError: database is locked``
— failing within ~1s of the attestation collect, far inside the 60s
``busy_timeout``. That signature is SQLITE_BUSY_SNAPSHOT, which bypasses
busy_timeout entirely: a tx-carrying proposal opens its WAL transaction at the
first ``apply_transaction_guarded`` savepoint anchor (v22+) and holds the read
snapshot through the whole gates wait, so any foreign commit to chain.db inside
the window (peer import, mempool write, sweep) stale-snapshots the commit.

``_propose_block_with_watchdog`` now retries the iteration on a fresh session
for sqlite lock errors only — each attempt re-derives head/txs deterministically
and the #4985 exception path has already returned drained txs to the pool —
before letting the round go to the next proposer slot.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest
from unittest.mock import MagicMock

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus import poa_lifecycle
from aitbc_chain.consensus.poa import PoAProposer

CHAIN = "lock-retry-fixture"


@contextmanager
def _null_session():
    yield None


def _proposer() -> PoAProposer:
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1000,
        max_txs_per_block=100,
    )
    proposer = PoAProposer(config=config, session_factory=_null_session)
    proposer._logger = MagicMock()
    return proposer


class _WrappedLock(Exception):
    """Stand-in for sqlalchemy.exc.OperationalError wrapping the DBAPI error."""

    def __init__(self) -> None:
        super().__init__("(sqlite3.OperationalError) database is locked")
        self.orig = sqlite3.OperationalError("database is locked")


@pytest.mark.asyncio
async def test_lock_error_retries_and_succeeds(monkeypatch):
    """First attempt loses the snapshot race; the retry on a fresh session seals."""
    proposer = _proposer()
    calls = 0

    async def _flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return True

    monkeypatch.setattr(proposer, "_propose_block", _flaky)
    monkeypatch.setattr(poa_lifecycle, "_PROPOSE_LOCK_BACKOFF_S", 0)

    assert await proposer._propose_block_with_watchdog() is True
    assert calls == 2


@pytest.mark.asyncio
async def test_wrapped_lock_error_is_retried(monkeypatch):
    """The SQLAlchemy-wrapped form (what the journal actually logs) retries too."""
    proposer = _proposer()
    calls = 0

    async def _flaky():
        nonlocal calls
        calls += 1
        if calls <= poa_lifecycle._PROPOSE_LOCK_RETRIES:
            raise _WrappedLock()
        return True

    monkeypatch.setattr(proposer, "_propose_block", _flaky)
    monkeypatch.setattr(poa_lifecycle, "_PROPOSE_LOCK_BACKOFF_S", 0)

    assert await proposer._propose_block_with_watchdog() is True
    assert calls == poa_lifecycle._PROPOSE_LOCK_RETRIES + 1


@pytest.mark.asyncio
async def test_lock_error_exhausts_retries_then_raises(monkeypatch):
    """Persistent contention still surfaces — bounded, never an infinite loop."""
    proposer = _proposer()
    calls = 0

    async def _always_locked():
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(proposer, "_propose_block", _always_locked)
    monkeypatch.setattr(poa_lifecycle, "_PROPOSE_LOCK_BACKOFF_S", 0)

    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block_with_watchdog()
    assert calls == poa_lifecycle._PROPOSE_LOCK_RETRIES + 1


@pytest.mark.asyncio
async def test_non_lock_error_is_not_retried(monkeypatch):
    """Only the lock failure class retries — everything else propagates at once."""
    proposer = _proposer()
    calls = 0

    async def _boom():
        nonlocal calls
        calls += 1
        raise ValueError("not a lock error")

    monkeypatch.setattr(proposer, "_propose_block", _boom)

    with pytest.raises(ValueError):
        await proposer._propose_block_with_watchdog()
    assert calls == 1


@pytest.mark.asyncio
async def test_other_operational_error_is_not_retried(monkeypatch):
    """An OperationalError that is not 'database is locked' must not retry."""
    proposer = _proposer()
    calls = 0

    async def _disk_full():
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(proposer, "_propose_block", _disk_full)

    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block_with_watchdog()
    assert calls == 1
