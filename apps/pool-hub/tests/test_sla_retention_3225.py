"""#3225 pins: SLA retention sweep + COUNT-based /v1/sla/status.

The audit found sla_metrics / sla_violations / capacity_snapshots growing
without bound (~21k metric rows on hub) and GET /v1/sla/status materializing
every open violation and last-hour metric row just to len() them.

These tests use a real async SQLite session — the models' PGUUID/JSON
columns map onto SQLite types (same fixture pattern as
test_sla_collector.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app.routers import sla as sla_router
from poolhub.database import get_session
from poolhub.models import (
    Base,
    CapacitySnapshot,
    Miner,
    SLAMetric,
    SLAViolation,
)
from poolhub.services.sla_collector import SLACollector
from poolhub.settings import settings

from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _miner(miner_id: str = "miner-1") -> Miner:
    return Miner(
        miner_id=miner_id,
        api_key_hash="x" * 64,
        addr="/ip4/127.0.0.1/tcp/9000",
        proto="tcp",
        gpu_vram_gb=24.0,
        gpu_name="RTX 4090",
        cpu_cores=16,
        ram_gb=64.0,
        max_parallel=4,
        base_price=Decimal("0.01"),
        wallet_address="0x" + "ab" * 20,
    )


def _metric(miner_id: str, ts: datetime, **kw) -> SLAMetric:
    return SLAMetric(
        miner_id=miner_id,
        metric_type=kw.pop("metric_type", "uptime"),
        metric_value=kw.pop("metric_value", 99.0),
        threshold=kw.pop("threshold", 95.0),
        timestamp=ts,
        **kw,
    )


def _violation(miner_id: str, ts: datetime, *, severity: str = "high", resolved: bool = False) -> SLAViolation:
    return SLAViolation(
        miner_id=miner_id,
        violation_type="uptime",
        severity=severity,
        metric_value=80.0,
        threshold=95.0,
        created_at=ts,
        resolved_at=ts + timedelta(hours=1) if resolved else None,
    )


def _snapshot(ts: datetime) -> CapacitySnapshot:
    return CapacitySnapshot(
        total_miners=1,
        active_miners=1,
        total_parallel_capacity=4,
        total_queue_length=0,
        capacity_utilization_pct=10.0,
        forecast_capacity=4,
        recommended_scaling="none",
        scaling_reason="",
        timestamp=ts,
    )


async def _count(session_factory, model) -> int:
    async with session_factory() as s:
        return int((await s.execute(select(func.count()).select_from(model))).scalar_one())


@pytest.mark.asyncio
async def test_purge_deletes_old_metrics_keeps_recent(session_factory):
    now = datetime.now(UTC)
    old = now - timedelta(days=settings.sla_metrics_retention_days + 1)
    recent = now - timedelta(days=1)
    async with session_factory() as s:
        s.add(_miner())
        s.add(_metric("miner-1", old))
        s.add(_metric("miner-1", recent))
        await s.commit()

    async with session_factory() as s:
        deleted = await SLACollector(s).purge_expired_sla_data()

    assert deleted["sla_metrics"] == 1
    assert await _count(session_factory, SLAMetric) == 1


@pytest.mark.asyncio
async def test_purge_resolved_violations_only_open_survives(session_factory):
    """Open violations are live state — an ancient unresolved row must NOT
    be purged even though it is far past the retention window."""
    now = datetime.now(UTC)
    ancient = now - timedelta(days=settings.sla_resolved_violations_retention_days + 30)
    async with session_factory() as s:
        s.add(_miner())
        s.add(_violation("miner-1", ancient, severity="critical", resolved=True))
        s.add(_violation("miner-1", ancient, severity="high", resolved=False))
        s.add(_violation("miner-1", now - timedelta(days=1), severity="low", resolved=True))
        await s.commit()

    async with session_factory() as s:
        deleted = await SLACollector(s).purge_expired_sla_data()

    assert deleted["sla_violations"] == 1
    async with session_factory() as s:
        severities = {row[0] for row in (await s.execute(select(SLAViolation.severity))).all()}
    # resolved-old gone; open-old and resolved-recent remain
    assert severities == {"high", "low"}


@pytest.mark.asyncio
async def test_purge_deletes_old_capacity_snapshots(session_factory):
    now = datetime.now(UTC)
    old = now - timedelta(days=settings.capacity_snapshots_retention_days + 1)
    recent = now - timedelta(days=1)
    async with session_factory() as s:
        s.add(_snapshot(old))
        s.add(_snapshot(recent))
        await s.commit()

    async with session_factory() as s:
        deleted = await SLACollector(s).purge_expired_sla_data()

    assert deleted["capacity_snapshots"] == 1
    assert await _count(session_factory, CapacitySnapshot) == 1


@pytest.mark.asyncio
async def test_purge_is_batched_until_empty(session_factory, monkeypatch):
    """A backlog larger than the batch size is fully drained — the loop
    cannot stop after the first batch."""
    monkeypatch.setattr(settings, "sla_retention_batch_size", 2)
    now = datetime.now(UTC)
    old = now - timedelta(days=settings.sla_metrics_retention_days + 1)
    async with session_factory() as s:
        s.add(_miner())
        for _ in range(5):
            s.add(_metric("miner-1", old, metric_type=f"m{uuid4().hex[:6]}"))
        await s.commit()

    async with session_factory() as s:
        deleted = await SLACollector(s).purge_expired_sla_data()

    assert deleted["sla_metrics"] == 5
    assert await _count(session_factory, SLAMetric) == 0


@pytest.mark.asyncio
async def test_collect_all_runs_retention(session_factory):
    """Collection is the only path that grows these tables — every collect
    pass must also bound them."""
    now = datetime.now(UTC)
    old = now - timedelta(days=settings.sla_metrics_retention_days + 1)
    async with session_factory() as s:
        s.add(_miner())
        s.add(_metric("miner-1", old))
        await s.commit()

    async with session_factory() as s:
        results = await SLACollector(s).collect_all_miner_metrics()

    assert results["retention_deleted"]["sla_metrics"] == 1
    # collection then writes fresh rows — assert none of the survivors is old
    cutoff = now - timedelta(days=settings.sla_metrics_retention_days)
    async with session_factory() as s:
        stale = (await s.execute(select(func.count()).select_from(SLAMetric).where(SLAMetric.timestamp < cutoff))).scalar_one()
    assert stale == 0


@pytest.mark.asyncio
async def test_status_uses_counts_not_row_loads(session_factory):
    """/sla/status must return identical semantics via COUNT queries — and
    the source must not materialize rows."""
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(_miner())
        s.add(_metric("miner-1", now, metric_type="uptime"))
        s.add(_metric("miner-1", now, metric_type="response_time"))
        s.add(_violation("miner-1", now, severity="critical", resolved=False))
        s.add(_violation("miner-1", now, severity="high", resolved=True))
        await s.commit()

    app = FastAPI()
    app.include_router(sla_router.router, prefix="/v1")

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = _override_get_db
    try:
        client = TestClient(app)
        resp = client.get("/v1/sla/status")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "critical"  # open critical violation
    assert body["active_violations"] == 1  # resolved high does not count
    assert body["recent_metrics_count"] == 2


def test_status_endpoint_source_uses_count_queries():
    """Source pin: /sla/status must not call the row-materializing getters."""
    import inspect

    src = inspect.getsource(sla_router.get_sla_status)
    assert "get_sla_violations" not in src
    assert "get_sla_metrics" not in src
    assert "count_open_violations_by_severity" in src
    assert "count_sla_metrics_since" in src


def test_getters_keep_limit_parameters():
    """The row-loading getters must keep their ``limit`` bounds — they are
    still used by the list endpoints."""
    import inspect

    assert "limit" in inspect.signature(SLACollector.get_sla_metrics).parameters
    assert "limit" in inspect.signature(SLACollector.get_sla_violations).parameters
