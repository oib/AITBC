from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, cast

from redis.asyncio import Redis
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Miner, MinerStatus
from ..settings import settings
from ..storage.redis_keys import RedisKeys


class MinerRepository:
    """Coordinates miner registry persistence across PostgreSQL and Redis."""

    def __init__(self, session: AsyncSession, redis: Redis) -> None:
        self._session = session
        self._redis = redis

    async def register_miner(
        self,
        miner_id: str,
        api_key_hash: str,
        *,
        addr: str,
        proto: str,
        gpu_vram_gb: float,
        gpu_name: str | None,
        cpu_cores: int,
        ram_gb: float,
        max_parallel: int,
        base_price: Decimal,
        tags: dict[str, Any],
        capabilities: list[str],
        region: str | None,
    ) -> Miner:
        miner = await self._session.get(Miner, miner_id)
        if miner is None:
            miner = Miner(
                miner_id=miner_id,
                api_key_hash=api_key_hash,
                addr=addr,
                proto=proto,
                gpu_vram_gb=gpu_vram_gb,
                gpu_name=gpu_name,
                cpu_cores=cpu_cores,
                ram_gb=ram_gb,
                max_parallel=max_parallel,
                base_price=base_price,
                tags=tags,
                capabilities=capabilities,
                region=region,
            )
            self._session.add(miner)
            status = MinerStatus(miner_id=miner_id)
            self._session.add(status)
        else:
            miner.addr = addr
            miner.proto = proto
            miner.gpu_vram_gb = gpu_vram_gb
            miner.gpu_name = gpu_name
            miner.cpu_cores = cpu_cores
            miner.ram_gb = ram_gb
            miner.max_parallel = max_parallel
            miner.base_price = base_price
            miner.tags = tags
            miner.capabilities = capabilities
            miner.region = region

        miner.last_seen_at = dt.datetime.now(dt.UTC)

        await self._session.flush()
        await self._session.commit()
        await self._sync_miner_to_redis(miner_id)
        return miner

    async def update_status(
        self,
        miner_id: str,
        *,
        queue_len: int | None = None,
        busy: bool | None = None,
        avg_latency_ms: int | None = None,
        temp_c: int | None = None,
        mem_free_gb: float | None = None,
    ) -> None:
        # #1399: defense in depth behind the schema bounds — a negative load,
        # latency or free-memory value must never reach MinerStatus.
        if queue_len is not None:
            queue_len = max(queue_len, 0)
        if avg_latency_ms is not None:
            avg_latency_ms = max(avg_latency_ms, 0)
        if mem_free_gb is not None:
            mem_free_gb = max(mem_free_gb, 0.0)
        stmt = (
            update(MinerStatus)
            .where(MinerStatus.miner_id == miner_id)
            .values(
                {
                    k: v
                    for k, v in {
                        "queue_len": queue_len,
                        "busy": busy,
                        "avg_latency_ms": avg_latency_ms,
                        "temp_c": temp_c,
                        "mem_free_gb": mem_free_gb,
                        "updated_at": dt.datetime.now(dt.UTC),
                    }.items()
                    if v is not None
                }
            )
        )
        await self._session.execute(stmt)

        miner = await self._session.get(Miner, miner_id)
        if miner:
            miner.last_seen_at = dt.datetime.now(dt.UTC)
        await self._session.flush()
        await self._session.commit()
        await self._sync_miner_to_redis(miner_id)

    async def touch_heartbeat(self, miner_id: str) -> None:
        miner = await self._session.get(Miner, miner_id)
        if miner is None:
            return
        now = dt.datetime.now(dt.UTC)
        miner.last_seen_at = now
        # The SLA collector reads MinerStatus.last_heartbeat_at, not
        # Miner.last_seen_at -- until now nothing wrote it, so every heartbeat
        # updated last_seen_at while sla_metrics read uptime=0 forever.
        status = await self._session.get(MinerStatus, miner_id)
        if status is None:
            status = MinerStatus(miner_id=miner_id)
            self._session.add(status)
        status.last_heartbeat_at = now
        await self._session.flush()
        await self._session.commit()
        await self._sync_miner_to_redis(miner_id)

    async def get_miner(self, miner_id: str) -> Miner | None:
        return await self._session.get(Miner, miner_id)

    async def iter_miners(self) -> list[Miner]:
        result = await self._session.execute(select(Miner))
        return list(result.scalars().all())

    async def get_status(self, miner_id: str) -> MinerStatus | None:
        return await self._session.get(MinerStatus, miner_id)

    async def list_active_miners(
        self, fresh_window_seconds: float | None = None
    ) -> list[tuple[Miner, MinerStatus | None, float]]:
        """Miners that checked in recently enough to be matchable (#1554).

        Postgres miner/miner_status rows never expire, so without a freshness
        filter a dead miner stayed matchable forever. The window defaults to
        ``heartbeat_grace_seconds + session_ttl_seconds`` — the same bound the
        Redis ranking keys already use. A miner counts as fresh on its most
        recent contact of either kind (heartbeat or status update).
        """
        window = (
            fresh_window_seconds
            if fresh_window_seconds is not None
            else float(settings.heartbeat_grace_seconds + settings.session_ttl_seconds)
        )
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=window)
        # #3844: push the freshness predicate into SQL. "Fresh" means the most
        # recent of last_seen_at / last_heartbeat_at is within the window —
        # equivalent to "at least one of them is >= cutoff" (NULLs fail the
        # comparison, matching the Python-side None checks below). Without the
        # WHERE, miner registration is anonymous so the table can grow without
        # bound and every /v1/match materialized every row. No LIMIT: the
        # health endpoint reports len() of this result as miners_online, so a
        # cap would silently undercount.
        stmt = (
            select(Miner, MinerStatus)
            .join(MinerStatus, MinerStatus.miner_id == Miner.miner_id, isouter=True)
            .where(
                or_(
                    Miner.last_seen_at >= cutoff,
                    MinerStatus.last_heartbeat_at >= cutoff,
                )
            )
        )
        result = await self._session.execute(stmt)
        records: list[tuple[Miner, MinerStatus | None, float]] = []

        def _aware(value: dt.datetime) -> dt.datetime:
            # sqlite drops tzinfo on DateTime(timezone=True) round-trips;
            # treat naive values as already-UTC (same convention as the SLA
            # collector's _as_utc).
            return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)

        for miner, status in result.all():
            last_seen = _aware(miner.last_seen_at) if miner.last_seen_at is not None else None
            if status is not None and status.last_heartbeat_at is not None:
                hb = _aware(status.last_heartbeat_at)
                if last_seen is None or hb > last_seen:
                    last_seen = hb
            if last_seen is None:
                continue
            if last_seen < cutoff:
                continue
            score = self._compute_score(miner, status)
            records.append((miner, status, score))
        return records

    async def _sync_miner_to_redis(self, miner_id: str) -> None:
        miner = await self._session.get(Miner, miner_id)
        if miner is None:
            return
        status = await self._session.get(MinerStatus, miner_id)

        payload = {
            "miner_id": miner.miner_id,
            "addr": miner.addr,
            "proto": miner.proto,
            "region": miner.region or "",
            "gpu_vram_gb": str(miner.gpu_vram_gb),
            "ram_gb": str(miner.ram_gb),
            "max_parallel": str(miner.max_parallel),
            "base_price": str(miner.base_price),
            "trust_score": str(miner.trust_score),
            "queue_len": str(status.queue_len if status else 0),
            "busy": str(status.busy if status else False),
        }

        redis_key = RedisKeys.miner_hash(miner_id)
        await self._redis.hset(redis_key, mapping=cast(Mapping[str, str], payload))  # type: ignore[arg-type]
        await self._redis.expire(redis_key, settings.session_ttl_seconds + settings.heartbeat_grace_seconds)

        score = self._compute_score(miner, status)
        ranking_key = RedisKeys.miner_rankings(miner.region)
        await self._redis.zadd(ranking_key, {miner_id: score})
        await self._redis.expire(ranking_key, settings.session_ttl_seconds + settings.heartbeat_grace_seconds)

    @staticmethod
    def _saturation_factor(value: float, reference: float) -> float:
        """``reference / (reference + value)`` ∈ (0, 1]: 1.0 at value ≤ 0,
        0.5 at value = reference, →0 as value → ∞.

        #3222: replaces ``min(1, 1/price)``, which saturated at 1.0 for every
        price ≤ 1 AIT — cheap and mid-priced miners ranked identically.
        """
        if value <= 0:
            return 1.0
        return reference / (reference + value)

    def _compute_score(self, miner: Miner, status: MinerStatus | None) -> float:
        weights = settings.default_score_weights
        load_factor = 1.0
        if status and miner.max_parallel:
            utilization = min(max(status.queue_len / max(miner.max_parallel, 1), 0.0), 1.0)
            load_factor = 1.0 - utilization
        price_factor = self._saturation_factor(float(miner.base_price), settings.score_reference_price_ait)
        # #3222: heartbeat-reported latency is the only signal pool-hub has —
        # it never times miner RPCs itself. Missing data scores neutral
        # (the reference value → factor 0.5), not perfect.
        latency_ms = getattr(status, "avg_latency_ms", None) if status else None
        latency_factor = self._saturation_factor(
            float(latency_ms) if latency_ms is not None else settings.score_reference_latency_ms,
            settings.score_reference_latency_ms,
        )
        trust_factor = min(max(float(miner.trust_score), 0.0), 1.0)
        # #3222: the capability weight was a constant 1.0 for every miner —
        # now a hardware blend vs the configured reference specs.
        capability_factor = (
            0.5 * min(float(getattr(miner, "gpu_vram_gb", 0) or 0) / settings.score_reference_vram_gb, 1.0)
            + 0.3 * min(float(getattr(miner, "ram_gb", 0) or 0) / settings.score_reference_ram_gb, 1.0)
            + 0.2 * min(float(getattr(miner, "cpu_cores", 0) or 0) / settings.score_reference_cpu_cores, 1.0)
        )
        return (
            (weights.capability * capability_factor)
            + (weights.price * price_factor)
            + (weights.latency * latency_factor)
            + (weights.load * load_factor)
            + (weights.trust * trust_factor)
        )
