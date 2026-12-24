"""#5064 pins — the void/phantom scans must not starve behind dead weight.

Gap in #5004: both scans take the N oldest rows with no cursor, so rows
that can never change state keep their slots forever and newer actionable
rows are never scanned:

- ``void_escrow_candidates``: a void row whose lock never sealed can NEVER
  be revived — revival requires positive confirmed-lock proof — yet it
  occupies its scan slot permanently. The scan must select only rows a
  confirmed lock could revive (the auditor's exact direction).
- ``phantom_void_candidates``: a locked row whose recorded hash is itself
  sealed is alive and awaiting settlement — nothing for the pass to do —
  yet it too occupies its slot until it settles. The scan must select only
  rows whose recorded lock is NOT confirmed (dead-lock rows to void, and
  different-hash rows the repair path needs).

The cap stays as a work bound — but every scanned row must be actionable.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Escrow, Transaction
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.escrow_settlement_sweeper_scan import (
    phantom_void_candidates,
    void_escrow_candidates,
)

CHAIN = "ait-testchain.local"
BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
NODE_WALLET = "0x" + "99" * 20
AMOUNT_UNITS = 360_000


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    s = Session(engine)
    yield s
    s.close()


def void_row(job: str, *, age_days: int) -> Escrow:
    return Escrow(
        job_id=job,
        chain_id=CHAIN,
        buyer=BUYER,
        provider=PROVIDER,
        amount=AMOUNT_UNITS,
        status="void",
        lock_tx_hash="0x" + job.replace("job-", "").ljust(64, "0")[:64],
        created_at=datetime.now(UTC) - timedelta(days=age_days),
    )


def locked_row(job: str, *, age_days: int, lock_hash: str) -> Escrow:
    return Escrow(
        job_id=job,
        chain_id=CHAIN,
        buyer=BUYER,
        provider=PROVIDER,
        amount=AMOUNT_UNITS,
        status="locked",
        lock_tx_hash=lock_hash,
        created_at=datetime.now(UTC) - timedelta(days=age_days),
    )


def confirmed_lock(job: str, tx_hash: str) -> Transaction:
    return Transaction(
        chain_id=CHAIN,
        tx_hash=tx_hash,
        sender=BUYER,
        recipient=NODE_WALLET,
        type="ESCROW_LOCK",
        value=AMOUNT_UNITS,
        status="confirmed",
        block_height=42,
        payload={"action": "escrow_lock", "job_id": job, "provider": PROVIDER},
        created_at=datetime.now(UTC),
    )


def _hash(n: int) -> str:
    return "0x" + str(n).rjust(64, "0")[:64]


class TestVoidScanSelectsOnlyRevivable:
    def test_void_row_without_confirmed_lock_is_not_scanned(self, session) -> None:
        # The exact-filter semantic: a void row with no confirmed lock can
        # never revive — it must not consume a scan slot.
        session.add(void_row("job-dead", age_days=30))
        session.commit()
        cands = void_escrow_candidates(session, max_rows=50)
        assert [c.job_id for c in cands] == []

    def test_void_row_with_confirmed_lock_is_scanned(self, session) -> None:
        # Control: the revivable row must always appear — the filter is a
        # strict superset of revivability, never narrower.
        session.add(void_row("job-late", age_days=1))
        session.add(confirmed_lock("job-late", "0x" + "ab" * 32))
        session.commit()
        cands = void_escrow_candidates(session, max_rows=50)
        assert [c.job_id for c in cands] == ["job-late"]

    def test_newer_revivable_row_not_starved_by_dead_mass(self, session) -> None:
        # The starvation pin: 50 older unrevivable void rows plus one newer
        # revivable row — pre-fix the cap admits only the 50 oldest and the
        # revivable row is never scanned; post-fix the dead mass filters out
        # and the revivable row is the ONLY candidate.
        for i in range(50):
            session.add(void_row(f"job-dead-{i:03d}", age_days=30))
        session.add(void_row("job-late", age_days=1))
        session.add(confirmed_lock("job-late", "0x" + "ab" * 32))
        session.commit()
        cands = void_escrow_candidates(session, max_rows=50)
        assert [c.job_id for c in cands] == ["job-late"]

    def test_confirmed_lock_on_other_chain_does_not_unlock_scan(self, session) -> None:
        # Precision control: the confirmed lock must be on the row's own
        # chain — a foreign-chain lock is not funding for this row.
        session.add(void_row("job-dead", age_days=30))
        foreign = confirmed_lock("job-dead", "0x" + "ab" * 32)
        foreign.chain_id = "other-chain"
        session.add(foreign)
        session.commit()
        cands = void_escrow_candidates(session, max_rows=50)
        assert [c.job_id for c in cands] == []

    def test_unconfirmed_lock_does_not_unlock_scan(self, session) -> None:
        # Precision control: a failed/pending lock proves nothing — only
        # confirmed-with-height counts.
        session.add(void_row("job-dead", age_days=30))
        failed = confirmed_lock("job-dead", "0x" + "ab" * 32)
        failed.status = "failed"
        session.add(failed)
        session.commit()
        cands = void_escrow_candidates(session, max_rows=50)
        assert [c.job_id for c in cands] == []


class TestPhantomScanSkipsSealedAliveRows:
    def test_locked_row_with_sealed_recorded_hash_is_not_scanned(self, session) -> None:
        # The exact-filter semantic: the row's own recorded lock sealed —
        # it is alive, awaiting settlement, nothing for the pass to do.
        session.add(locked_row("job-alive", age_days=30, lock_hash=_hash(1)))
        session.add(confirmed_lock("job-alive", _hash(1)))
        session.commit()
        now = datetime.now(UTC)
        cands = phantom_void_candidates(session, now, min_age_seconds=3600, max_rows=50)
        assert [c.job_id for c in cands] == []

    def test_locked_row_with_dead_recorded_hash_is_scanned(self, session) -> None:
        # Control: a dead lock must stay scanned — it is exactly what the
        # void half of the pass exists for.
        session.add(locked_row("job-dead", age_days=30, lock_hash=_hash(1)))
        session.commit()
        now = datetime.now(UTC)
        cands = phantom_void_candidates(session, now, min_age_seconds=3600, max_rows=50)
        assert [c.job_id for c in cands] == ["job-dead"]

    def test_locked_row_sealed_under_other_hash_is_scanned(self, session) -> None:
        # Control: the repair path's input — the recorded hash is dead but
        # a same-binding lock sealed under another hash. The row MUST stay
        # scanned or the repair never fires.
        session.add(locked_row("job-repair", age_days=30, lock_hash=_hash(1)))
        session.add(confirmed_lock("job-repair", _hash(2)))
        session.commit()
        now = datetime.now(UTC)
        cands = phantom_void_candidates(session, now, min_age_seconds=3600, max_rows=50)
        assert [c.job_id for c in cands] == ["job-repair"]

    def test_newer_dead_row_not_starved_by_alive_mass(self, session) -> None:
        # The starvation pin: 50 older alive rows (sealed locks) plus one
        # newer dead-lock row — pre-fix the cap admits only the oldest and
        # the dead row's void never happens; post-fix the alive mass filters
        # out and the dead row is the ONLY candidate.
        for i in range(50):
            session.add(locked_row(f"job-alive-{i:03d}", age_days=30, lock_hash=_hash(100 + i)))
            session.add(confirmed_lock(f"job-alive-{i:03d}", _hash(100 + i)))
        session.add(locked_row("job-dead", age_days=2, lock_hash=_hash(1)))
        session.commit()
        now = datetime.now(UTC)
        cands = phantom_void_candidates(session, now, min_age_seconds=3600, max_rows=50)
        assert [c.job_id for c in cands] == ["job-dead"]
