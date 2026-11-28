"""#3224 pins: silent miners are excluded from SLA scoring and capacity counts.

The audit found hub1's pool-hub reporting SLA 'critical' since 25 Oct for a
miner last seen 26 Aug that heartbeats hub only — SLA collection scored
every Miner row ever registered, and capacity snapshots counted never-seen
miners as available. Miners silent beyond
``settings.sla_silent_retirement_hours`` are now excluded, and their open
violations resolve as retired.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.models import (
    Base,
    CapacitySnapshot,
    Miner,
    MinerStatus,
    SLAMetric,
    SLAViolation,
)
from poolhub.services.sla_collector import SLACollector
from poolhub.settings import settings


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _hours_ago(h: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=h)


def _miner(miner_id: str, *, last_seen_at: datetime | None = None, max_parallel: int = 4) -> Miner:
    return Miner(
        miner_id=miner_id,
        api_key_hash=(miner_id.encode().hex() * 4)[:128],
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=24.0,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=max_parallel,
        base_price=Decimal("0.01"),
        wallet_address="0x" + "ab" * 20,
        last_seen_at=last_seen_at,
    )


def _status(miner_id: str, *, heartbeat_at: datetime | None = None, busy: bool = False) -> MinerStatus:
    return MinerStatus(miner_id=miner_id, last_heartbeat_at=heartbeat_at, busy=busy)


def _open_violation(miner_id: str, *, severity: str = "critical", vtype: str = "uptime_pct") -> SLAViolation:
    return SLAViolation(
        miner_id=miner_id,
        violation_type=vtype,
        severity=severity,
        metric_value=0.0,
        threshold=95.0,
        created_at=datetime.now(UTC) - timedelta(days=30),
    )


@pytest.mark.asyncio
async def test_silent_miner_excluded_from_scoring(session_factory):
    """A miner last heard from beyond the retirement window gets no metric
    rows and is reported as excluded — the hub1 stale-row case."""
    silent_age = settings.sla_silent_retirement_hours + 24
    async with session_factory() as s:
        s.add(_miner("stale", last_seen_at=_hours_ago(silent_age)))
        s.add(_status("stale", heartbeat_at=_hours_ago(silent_age)))
        await s.commit()

    async with session_factory() as s:
        results = await SLACollector(s).collect_all_miner_metrics()

    assert results["miners_processed"] == 0
    assert results["miners_excluded_silent"] == 1
    assert results["silent_miners"] == ["stale"]
    async with session_factory() as s:
        metrics = (await s.execute(select(func.count()).select_from(SLAMetric))).scalar_one()
    assert metrics == 0


@pytest.mark.asyncio
async def test_silent_miner_open_violation_resolves_as_retired(session_factory):
    """The permanent-critical bug: an open violation on a silent miner must
    resolve (marked), while a scored miner's violation lifecycle is untouched."""
    silent_age = settings.sla_silent_retirement_hours + 24
    async with session_factory() as s:
        s.add(_miner("stale", last_seen_at=_hours_ago(silent_age)))
        s.add(_status("stale", heartbeat_at=_hours_ago(silent_age)))
        s.add(_open_violation("stale", severity="critical"))
        # scored miner: heartbeat 1h ago — inside the 24h window but past the
        # 300s dead threshold, so it keeps violating and stays open.
        s.add(_miner("recent", last_seen_at=_hours_ago(1)))
        s.add(_status("recent", heartbeat_at=_hours_ago(1)))
        s.add(_open_violation("recent", severity="high", vtype="response_time_ms"))
        await s.commit()

    async with session_factory() as s:
        await SLACollector(s).collect_all_miner_metrics()

    async with session_factory() as s:
        rows = (await s.execute(select(SLAViolation))).scalars().all()
    by_miner = {v.miner_id: v for v in rows}
    assert by_miner["stale"].resolved_at is not None
    assert by_miner["stale"].meta_data["resolved_reason"] == "miner_silent_retirement"
    # response_time_ms has no match results → no metric persisted → the
    # recent miner's open violation must remain open.
    assert by_miner["recent"].resolved_at is None


@pytest.mark.asyncio
async def test_never_seen_miner_is_silent(session_factory):
    """Registration creates a MinerStatus row with last_heartbeat_at=NULL and
    stamps last_seen_at at register time — a miner that registered long ago
    and never heartbeated is silent, not 'available'."""
    async with session_factory() as s:
        s.add(_miner("never-beat", last_seen_at=_hours_ago(settings.sla_silent_retirement_hours + 1)))
        s.add(_status("never-beat", heartbeat_at=None))
        await s.commit()

    async with session_factory() as s:
        results = await SLACollector(s).collect_all_miner_metrics()

    assert results["miners_excluded_silent"] == 1
    assert results["silent_miners"] == ["never-beat"]


@pytest.mark.asyncio
async def test_fresh_miner_still_scored_and_violates(session_factory):
    """A miner inside the window keeps the old behavior: dead heartbeat →
    uptime 0 → critical violation opened."""
    async with session_factory() as s:
        s.add(_miner("flaky", last_seen_at=_hours_ago(1)))
        s.add(_status("flaky", heartbeat_at=_hours_ago(1)))
        await s.commit()

    async with session_factory() as s:
        results = await SLACollector(s).collect_all_miner_metrics()

    assert results["miners_processed"] == 1
    assert results.get("miners_excluded_silent", 0) == 0
    async with session_factory() as s:
        v = (await s.execute(select(SLAViolation).where(SLAViolation.miner_id == "flaky"))).scalar_one()
    assert v.resolved_at is None
    assert v.severity == "critical"


@pytest.mark.asyncio
async def test_returning_miner_is_scored_again(session_factory):
    """Exclusion is not retirement-by-deletion: once the miner heartbeats
    again it re-enters scoring on the next pass."""
    silent_age = settings.sla_silent_retirement_hours + 24
    async with session_factory() as s:
        s.add(_miner("back", last_seen_at=_hours_ago(silent_age)))
        s.add(_status("back", heartbeat_at=_hours_ago(silent_age)))
        await s.commit()

    async with session_factory() as s:
        await SLACollector(s).collect_all_miner_metrics()
        # miner comes back: heartbeat now
        miner = await s.get(Miner, "back")
        miner.last_seen_at = datetime.now(UTC)
        status = await s.get(MinerStatus, "back")
        status.last_heartbeat_at = datetime.now(UTC)
        await s.commit()
        results = await SLACollector(s).collect_all_miner_metrics()

    assert results["miners_processed"] == 1
    assert results.get("miners_excluded_silent", 0) == 0
    async with session_factory() as s:
        metrics = (
            await s.execute(select(func.count()).select_from(SLAMetric).where(SLAMetric.miner_id == "back"))
        ).scalar_one()
    assert metrics > 0


@pytest.mark.asyncio
async def test_capacity_counts_only_fresh_miners(session_factory):
    """Capacity snapshots must not count silent or never-seen miners —
    neither in total/active nor in total_parallel_capacity."""
    silent_age = settings.sla_silent_retirement_hours + 24
    async with session_factory() as s:
        s.add(_miner("live", last_seen_at=datetime.now(UTC), max_parallel=4))
        s.add(_status("live", heartbeat_at=datetime.now(UTC), busy=False))
        s.add(_miner("busy-live", last_seen_at=datetime.now(UTC), max_parallel=8))
        s.add(_status("busy-live", heartbeat_at=datetime.now(UTC), busy=True))
        s.add(_miner("stale", last_seen_at=_hours_ago(silent_age), max_parallel=16))
        s.add(_status("stale", heartbeat_at=_hours_ago(silent_age), busy=False))
        s.add(_miner("never-beat", last_seen_at=_hours_ago(silent_age), max_parallel=32))
        s.add(_status("never-beat", heartbeat_at=None, busy=False))
        await s.commit()

    async with session_factory() as s:
        cap = await SLACollector(s).collect_capacity_availability()

    assert cap["total_miners"] == 2
    assert cap["active_miners"] == 1
    assert cap["capacity_availability_pct"] == 50.0
    async with session_factory() as s:
        snap = (await s.execute(select(CapacitySnapshot))).scalar_one()
    assert snap.total_parallel_capacity == 12  # 4 + 8 — not 60
    assert snap.total_miners == 2


@pytest.mark.asyncio
async def test_capacity_all_silent_returns_zeros(session_factory):
    """Every miner silent → honest zeros, no divide-by-zero, no snapshot."""
    silent_age = settings.sla_silent_retirement_hours + 24
    async with session_factory() as s:
        s.add(_miner("stale", last_seen_at=_hours_ago(silent_age)))
        s.add(_status("stale", heartbeat_at=_hours_ago(silent_age)))
        await s.commit()

    async with session_factory() as s:
        cap = await SLACollector(s).collect_capacity_availability()

    assert cap == {"total_miners": 0, "active_miners": 0, "capacity_availability_pct": 0.0}
    async with session_factory() as s:
        snaps = (await s.execute(select(func.count()).select_from(CapacitySnapshot))).scalar_one()
    assert snaps == 0
