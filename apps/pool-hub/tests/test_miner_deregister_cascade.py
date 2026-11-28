"""Pins for #3214 (AUDIT-POOLHUB-DEREGISTER-MINER-ORM-NULLIFIES-CHILD-FK-500).

The #3059 squat-recovery path ``DELETE /v1/miners/{miner_id}`` failed with
``IntegrityError`` for every miner carrying ``service_configs``,
``sla_metrics`` or ``sla_violations`` rows: those three children reached
``Miner`` only through a plain ``backref``, so the ORM's default cascade
nulled the non-nullable child FKs instead of letting the DB-level
``ON DELETE CASCADE`` fire. SLA collection is on, so every live miner has
sla_metrics — the recovery path was dead for all of them.

Post-fix the ``Miner`` side carries ``cascade="all, delete-orphan"`` on all
three relationships, so the ORM deletes the child rows explicitly. These
tests run against real SQLite sessions (the suite's ``FakeSession`` cannot
exercise ORM cascade) — the pre-fix code fails here with the same
NOT NULL violation Postgres raised.

Financial history is intentionally NOT cascade-deleted:
``reward_payouts``/``reward_shares``/``match_results`` carry no FK to
``miners`` (see the endpoint docstring) and must survive deregistration.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from poolhub.app.routers.miners import deregister_miner
from poolhub.models import (
    Base,
    Feedback,
    MatchRequest,
    MatchResult,
    Miner,
    MinerStatus,
    RewardPayout,
    RewardShare,
    ServiceConfig,
    SLAMetric,
    SLAViolation,
)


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
        region="eu-1",
    )


def _seed_children(miner_id: str) -> None:
    """Every table with an FK to miners.miner_id gets a row."""
    return [
        MinerStatus(miner_id=miner_id),
        ServiceConfig(miner_id=miner_id, service_type="whisper"),
        SLAMetric(miner_id=miner_id, metric_type="uptime", metric_value=99.9, threshold=99.0),
        SLAViolation(
            miner_id=miner_id,
            violation_type="uptime",
            severity="high",
            metric_value=95.0,
            threshold=99.0,
        ),
        Feedback(job_id="job-1", miner_id=miner_id, outcome="success"),
    ]


async def _count(session, model, miner_id: str) -> int:
    return (await session.execute(select(func.count()).select_from(model).where(model.miner_id == miner_id))).scalar_one()


@pytest.mark.asyncio
async def test_deregister_deletes_miner_and_all_fk_children(session_factory) -> None:
    """The recovery path must succeed for a fully-loaded miner: every child
    table with an FK to miners is emptied by the delete, not left to violate
    the NOT NULL constraint (the #3214 IntegrityError)."""
    async with session_factory() as s:
        s.add(_miner())
        for child in _seed_children("miner-1"):
            s.add(child)
        await s.commit()

    async with session_factory() as s:
        redis = MagicMock()
        redis.delete = AsyncMock()
        redis.zrem = AsyncMock()
        result = await deregister_miner("miner-1", s, redis, {"role": "operator"})  # type: ignore[arg-type]
        assert result == {"success": True, "miner_id": "miner-1", "deleted": True}

    async with session_factory() as s:
        assert await s.get(Miner, "miner-1") is None
        for model in (MinerStatus, ServiceConfig, SLAMetric, SLAViolation, Feedback):
            assert await _count(s, model, "miner-1") == 0, model.__tablename__


@pytest.mark.asyncio
async def test_deregister_retains_financial_and_match_history(session_factory) -> None:
    """reward_payouts / reward_shares / match_results have no FK to miners —
    they are payout audit history and must NOT be cascade-deleted. This pins
    the deliberate asymmetry so a future 'fix' can't silently destroy unpaid
    or paid reward records."""
    async with session_factory() as s:
        s.add(_miner())
        req = MatchRequest(job_id="job-1", requirements={})
        s.add(req)
        await s.flush()
        s.add(MatchResult(request_id=req.id, miner_id="miner-1", score=0.9))
        s.add(RewardPayout(miner_id="miner-1", chain_id="ait-hub", epoch_number=7, amount=100))
        s.add(
            RewardShare(
                miner_id="miner-1",
                chain_id="ait-hub",
                epoch_number=7,
                shares=50,
                evidence_tx_hash="0x" + "ab" * 32,
            )
        )
        for child in _seed_children("miner-1"):
            s.add(child)
        await s.commit()

    async with session_factory() as s:
        redis = MagicMock()
        redis.delete = AsyncMock()
        redis.zrem = AsyncMock()
        await deregister_miner("miner-1", s, redis, {"role": "operator"})  # type: ignore[arg-type]

    async with session_factory() as s:
        assert await s.get(Miner, "miner-1") is None
        # No-FK history survives deregistration.
        assert (
            await s.execute(select(func.count()).select_from(RewardPayout).where(RewardPayout.miner_id == "miner-1"))
        ).scalar_one() == 1
        assert (
            await s.execute(select(func.count()).select_from(RewardShare).where(RewardShare.miner_id == "miner-1"))
        ).scalar_one() == 1
        assert (
            await s.execute(select(func.count()).select_from(MatchResult).where(MatchResult.miner_id == "miner-1"))
        ).scalar_one() == 1
