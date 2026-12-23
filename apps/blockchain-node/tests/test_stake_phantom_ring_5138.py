"""AUDIT-BN-STAKE-PASS-CAP-1 (#5138): the phantom pass must reach every row in the end.

``_load_candidates`` takes the ``max_rows`` lowest ids once per pass and keeps
no position: rows whose state never changes (backed active rows, dead void
rows) occupy the front of the window forever, so anything beyond the cap is
never scanned. Fix: a rotation watermark per list, mirroring the escrow
fee-sweep ring — each pass examines the next window after the watermark and
wraps around, so every row is reached within one full cycle.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from eth_keys import keys
from sqlmodel import Session, create_engine
from sqlalchemy.pool import StaticPool

from aitbc_chain.base_models import Transaction, _to_ait_address
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Stake
from aitbc_chain.rpc import stake_phantom_sweeper as sps

pytestmark = pytest.mark.asyncio

CHAIN = "test"
VOTER_KEY = keys.PrivateKey(b"\x33" * 32)
VOTER = VOTER_KEY.public_key.to_checksum_address()
NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=3)


def _hash(n: int) -> str:
    return "0x" + f"{n:064x}"


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


def _scope_for(engine):
    @contextmanager
    def _session_scope(*args, **kwargs):
        with Session(engine) as session:
            yield session

    return _session_scope


@pytest.fixture(autouse=True)
def _pass_setup(monkeypatch, engine):
    monkeypatch.setattr(sps, "session_scope", _scope_for(engine))
    monkeypatch.setattr(sps, "_proposer_pending_hashes", AsyncMock(return_value=set()))
    monkeypatch.setattr(sps.settings, "stake_phantom_min_age_seconds", 3600)
    monkeypatch.setattr(sps.settings, "stake_phantom_max_rows", 2)
    monkeypatch.setenv("STAKE_PHANTOM_PASS_ENABLED", "true")
    monkeypatch.delenv("STAKE_PHANTOM_PASS_DRY_RUN", raising=False)
    # the ring position is module state — reset it or tests order-depend
    for name in ("_active_pass_watermark", "_void_pass_watermark"):
        monkeypatch.setattr(sps, name, 0, raising=False)


def _seed_stake(engine, *, n: int, status: str = "active", backed: bool) -> int:
    """One aged stake row with a distinct lock hash; ``backed`` seeds the
    confirmed STAKE_LOCK, otherwise the hash never exists anywhere."""
    with Session(engine) as session:
        row = Stake(
            chain_id=CHAIN,
            address=_to_ait_address(VOTER),
            amount=500,
            locked_until=NOW + timedelta(days=30),
            status=status,
            lock_tx_hashes=[_hash(n)],
        )
        row.created_at = OLD
        session.add(row)
        session.commit()
        session.refresh(row)
        row_id = int(row.id)
    if backed:
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=_hash(n),
                    block_height=100,
                    sender=_to_ait_address(VOTER),
                    recipient="0x" + "00" * 19 + "01",
                    value=500,
                    type="STAKE_LOCK",
                    status="confirmed",
                )
            )
            session.commit()
    return row_id


def _row_status(engine, stake_id: int) -> str:
    with Session(engine) as session:
        return str(session.get(Stake, stake_id).status)


async def test_phantom_beyond_the_cap_is_voided(engine):
    """The audit's defect row: good rows filling the window must not starve a
    later phantom. cap=2, three backed rows in front, phantom at the end —
    reached on the second pass by the ring."""
    for n in (1, 2, 3):
        _seed_stake(engine, n=n, backed=True)
    phantom = _seed_stake(engine, n=4, backed=False)
    await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, phantom) == "active"  # genuinely not reached yet
    stats2 = await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, phantom) == "void"
    assert stats2["voided"] == 1, stats2


async def test_late_sealed_void_beyond_the_cap_is_revived(engine):
    """The audit's worse half: dead void rows filling the window must not
    starve a later void row whose lock sealed late — the staker's row would
    read void forever while the money sits locked."""
    for n in (1, 2, 3):
        _seed_stake(engine, n=n, status="void", backed=False)  # dead forever
    late = _seed_stake(engine, n=4, status="void", backed=True)  # lock sealed late
    await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, late) == "void"  # not reached yet
    stats2 = await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, late) == "active"
    assert stats2["revived"] == 1, stats2


async def test_within_cap_voids_in_one_pass_control(engine):
    """Control — inside the window the pass acts immediately, before and after."""
    _seed_stake(engine, n=1, backed=True)
    phantom = _seed_stake(engine, n=2, backed=False)
    stats = await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, phantom) == "void"
    assert stats["voided"] == 1, stats


async def test_ring_watermark_advances_and_wraps(engine):
    """Whitebox ring mechanics: the watermark walks the id space and wraps.
    Five permanent rows, cap 2: after pass 1 the ring sits at row 2, after
    pass 2 at row 4, pass 3 scans the tail plus wrap fill and the watermark
    lands on the fill's end — pass 4 resumes from there. Pre-fix there is no
    watermark at all (the defect this row fixes)."""
    for n in (1, 2, 3, 4, 5):
        _seed_stake(engine, n=n, backed=True)
    await sps.stake_phantom_pass_once(NOW)
    assert sps._active_pass_watermark == 2
    await sps.stake_phantom_pass_once(NOW)
    assert sps._active_pass_watermark == 4
    await sps.stake_phantom_pass_once(NOW)
    # tail row 5 plus wrap fill starting at row 1 — the ring continues at 1
    assert sps._active_pass_watermark == 1
    await sps.stake_phantom_pass_once(NOW)
    assert sps._active_pass_watermark == 3


async def test_deeply_buried_phantom_reached_within_one_cycle(engine):
    """The audit's 120-in-front shape at small scale: even far beyond the cap,
    one full cycle suffices — three passes at cap 2 for five rows in front."""
    for n in range(1, 6):
        _seed_stake(engine, n=n, backed=True)
    phantom = _seed_stake(engine, n=6, backed=False)
    for _ in range(3):
        await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, phantom) == "void"


def _seed_confirmed_lock(engine, n: int) -> None:
    """The lock arriving LATE — after the row was already scanned dead."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=_hash(n),
                block_height=101,
                sender=_to_ait_address(VOTER),
                recipient="0x" + "00" * 19 + "01",
                value=500,
                type="STAKE_LOCK",
                status="confirmed",
            )
        )
        session.commit()


async def test_rescan_revives_when_the_lock_seals_after_the_first_scan(engine):
    """The revival semantics the ring actually exists for: a void row scanned
    while its lock is nowhere must be re-examined by later passes — the lock
    can seal at any time. Without the wrap the ring dies at the end of the id
    space after one pass and the revival never comes."""
    row = _seed_stake(engine, n=1, status="void", backed=False)
    await sps.stake_phantom_pass_once(NOW)
    assert _row_status(engine, row) == "void"  # genuinely dead at scan time
    _seed_confirmed_lock(engine, 1)  # the late seal
    revived = False
    for _ in range(3):  # within a cycle the ring must come back around
        await sps.stake_phantom_pass_once(NOW)
        if _row_status(engine, row) == "active":
            revived = True
            break
    assert revived, "a void row whose lock late-seals after the first scan must be revived on re-scan"
