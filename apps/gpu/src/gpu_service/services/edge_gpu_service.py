"""
Edge GPU service for managing GPU operations
"""

import asyncio
import os
import re
import subprocess
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import update as sa_update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.utils.env import subprocess_env

from ..config import settings
from ..domain.gpu_market import (
    BOOKABLE_GPU_STATUSES,
    CONSUMER_GPU_PROFILES,
    ConsumerGPUProfile,
    EdgeGPUMetrics,
    GPUArchitecture,
    GPUJobQueue,
    GPUJobStatus,
    GPURegistry,
)

logger = get_logger(__name__)

# Expected operational failure surface: DB session work, redis queue mirror,
# nvidia-smi subprocess probes, and the data-shape errors profile/metric
# payloads can raise.
_OPS_ERRORS = (
    SQLAlchemyError,
    RedisError,
    OSError,
    subprocess.SubprocessError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
)


def probe_cuda_version() -> str:
    """CUDA toolkit version from the ``nvidia-smi`` banner, or "" when unknown.

    ``--query-gpu`` exposes ``driver_version`` but no CUDA version — the CUDA
    version only appears in the plain ``nvidia-smi`` output ("CUDA Version:
    12.x"), so it needs its own probe (#2404).
    """
    try:
        result = subprocess.run(
            ["nvidia-smi"],
            capture_output=True,
            text=True,
            timeout=10,
            env=subprocess_env(),
        )
    except _OPS_ERRORS:
        return ""
    match = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+)", result.stdout)
    return match.group(1) if match else ""


class JobStateError(ValueError):
    """Raised when a GPU job transition is requested from an invalid state."""


_redis_client: Redis | None = None


def _redis() -> Redis:
    """Lazy module-level async Redis client for the GPU job queue mirror."""
    global _redis_client
    if _redis_client is None:
        _redis_client = Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
        )
    return _redis_client


async def close_redis_client() -> None:
    """Release the shared Redis connection pool (GPU service shutdown)."""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def _gpu_queue_key(gpu_id: str) -> str:
    return f"aitbc:gpu:queue:{gpu_id}"


def _gpu_queue_member(job: GPUJobQueue) -> str:
    """Redis mirror member: queued_at|job_id (score is negative priority)."""
    return f"{job.created_at.isoformat()}|{job.id}"


class EdgeGPUService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_profiles(
        self, architecture: GPUArchitecture | None = None, edge_optimized: bool | None = None, min_memory_gb: int | None = None
    ) -> list[ConsumerGPUProfile]:
        """List consumer GPU profiles with optional filters"""
        try:
            await self.seed_profiles()
            stmt = select(ConsumerGPUProfile)
            if architecture:
                stmt = stmt.where(ConsumerGPUProfile.architecture == architecture)
            if edge_optimized is not None:
                stmt = stmt.where(ConsumerGPUProfile.edge_optimized == edge_optimized)
            if min_memory_gb is not None:
                stmt = stmt.where(ConsumerGPUProfile.memory_gb >= min_memory_gb)  # type: ignore[operator]
            result = await self.session.execute(stmt)
            return list(result.scalars().all())
        except _OPS_ERRORS as e:
            logger.error("Failed to list GPU profiles: %s", e)
            return []

    async def list_metrics(self, gpu_id: str, limit: int = 100) -> list[EdgeGPUMetrics]:
        """List edge GPU metrics for a specific GPU"""
        limit = max(1, min(limit, 500))
        try:
            stmt = (
                select(EdgeGPUMetrics)
                .where(EdgeGPUMetrics.gpu_id == gpu_id)
                .order_by(EdgeGPUMetrics.timestamp.desc())  # type: ignore[attr-defined]
                .limit(limit)
            )
            result = await self.session.execute(stmt)
            return list(result.scalars().all())
        except _OPS_ERRORS as e:
            logger.error("Failed to list GPU metrics for %s: %s", gpu_id, e)
            return []

    async def create_metric(self, payload: dict[str, Any]) -> EdgeGPUMetrics:
        metric = EdgeGPUMetrics(**payload)
        self.session.add(metric)
        await self.session.commit()
        await self.session.refresh(metric)
        return metric

    async def seed_profiles(self) -> None:
        """Seed consumer GPU profiles into database"""
        try:
            result = await self.session.execute(select(ConsumerGPUProfile.gpu_model))
            existing_models = {row[0] for row in result.all()}
            created = 0
            for profile in CONSUMER_GPU_PROFILES.values():
                if profile["gpu_model"] in existing_models:
                    continue
                self.session.add(ConsumerGPUProfile(**profile))
                created += 1
            if created:
                await self.session.commit()
        except _OPS_ERRORS as e:
            await self.session.rollback()
            logger.warning("Failed to seed GPU profiles: %s", e)

    def _discover_gpus_via_nvidia_smi(self) -> list[dict[str, Any]]:
        """Discover GPUs using nvidia-smi command"""
        try:
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=index,name,memory.total,driver_version,uuid", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=10,
                env=subprocess_env(),
            )
            if result.returncode != 0:
                logger.warning("nvidia-smi failed: %s", result.stderr)
                return []
            cuda_version = probe_cuda_version()
            gpus = []
            for line in result.stdout.strip().split("\n"):
                if not line:
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    gpus.append(
                        {
                            "index": int(parts[0]),
                            "name": parts[1],
                            "memory_mb": int(parts[2]),
                            "driver_version": parts[3] if len(parts) > 3 else "unknown",
                            "cuda_version": cuda_version,
                            "uuid": parts[4] if len(parts) > 4 else "",
                        }
                    )
            return gpus
        except FileNotFoundError:
            logger.warning("nvidia-smi not found - GPU discovery skipped")
            return []
        except subprocess.TimeoutExpired:
            logger.warning("nvidia-smi timeout - GPU discovery skipped")
            return []
        except _OPS_ERRORS as e:
            logger.error("Error running nvidia-smi: %s", e)
            return []

    async def discover_and_register_edge_gpus(self, miner_id: str) -> dict[str, Any]:
        """Scan and register edge GPUs for a miner"""
        try:
            discovered_gpus = await asyncio.to_thread(self._discover_gpus_via_nvidia_smi)
            if not discovered_gpus:
                logger.info("No GPUs discovered via nvidia-smi for miner %s", miner_id)
                stmt = select(GPURegistry).where(GPURegistry.miner_id == miner_id)
                result = await self.session.execute(stmt)
                existing_gpus = result.scalars().all()
                gpu_list = [
                    {
                        "id": gpu.id,
                        "model": gpu.model,
                        "memory_gb": gpu.memory_gb,
                        "region": gpu.region,
                        "status": gpu.status,
                        "capabilities": gpu.capabilities,
                    }
                    for gpu in existing_gpus
                ]
                return {
                    "miner_id": miner_id,
                    "gpus": gpu_list,
                    "registered": len(existing_gpus),
                    "edge_optimized": 0,
                    "discovery_method": "database_fallback",
                }
            registered_count = 0
            gpu_list = []
            for gpu_info in discovered_gpus:
                hardware_uuid = gpu_info.get("uuid")
                gpu_id = f"gpu_{miner_id}_{gpu_info['index']}"

                if hardware_uuid:
                    stmt = select(GPURegistry).where(GPURegistry.hardware_uuid == hardware_uuid)
                else:
                    stmt = select(GPURegistry).where(GPURegistry.id == gpu_id)
                result = await self.session.execute(stmt)
                candidate = result.scalar_one_or_none()
                if candidate is not None and candidate.miner_id != miner_id:
                    # #3722: a hardware_uuid (or id) already registered by a
                    # different miner is not this miner's GPU — never list or
                    # rewrite the owner's row.
                    logger.warning(
                        "Edge scan for miner %s skipping %s: already registered by miner %s",
                        miner_id,
                        gpu_id,
                        candidate.miner_id,
                    )
                    continue
                existing = candidate
                if existing:
                    existing.model = gpu_info["name"]
                    existing.memory_gb = gpu_info["memory_mb"] // 1024
                    existing.cuda_version = gpu_info.get("cuda_version") or "unknown"
                    existing.chain_id = settings.default_chain_id
                    if hardware_uuid:
                        existing.hardware_uuid = hardware_uuid
                    # #1388: rediscovery must not un-commit a booked/in_use GPU.
                    if existing.status in BOOKABLE_GPU_STATUSES:
                        existing.status = "available"
                    gpu_list.append(
                        {
                            "id": existing.id,
                            "model": existing.model,
                            "memory_gb": existing.memory_gb,
                            "region": existing.region,
                            "status": existing.status,
                            "capabilities": existing.capabilities,
                        }
                    )
                else:
                    new_gpu = GPURegistry(
                        id=gpu_id,
                        miner_id=miner_id,
                        chain_id=settings.default_chain_id,
                        model=gpu_info["name"],
                        memory_gb=gpu_info["memory_mb"] // 1024,
                        cuda_version=gpu_info.get("cuda_version") or "unknown",
                        status="available",
                        hardware_uuid=hardware_uuid,
                        capabilities=["edge", "inference"],
                    )
                    self.session.add(new_gpu)
                    gpu_list.append(
                        {
                            "id": new_gpu.id,
                            "model": new_gpu.model,
                            "memory_gb": new_gpu.memory_gb,
                            "region": new_gpu.region,
                            "status": new_gpu.status,
                            "capabilities": new_gpu.capabilities,
                        }
                    )
                    registered_count += 1
            await self.session.commit()
            return {
                "miner_id": miner_id,
                "gpus": gpu_list,
                "registered": registered_count,
                "edge_optimized": len(gpu_list),
                "discovery_method": "nvidia_smi",
            }
        except _OPS_ERRORS as e:
            await self.session.rollback()
            logger.error("Failed to discover GPUs for miner %s: %s", miner_id, e)
            return {"miner_id": miner_id, "gpus": [], "registered": 0, "edge_optimized": 0, "error": str(e)}

    async def queue_job(self, gpu_id: str, client_id: str, priority: int, payload: dict[str, Any]) -> GPUJobQueue:
        """Enqueue a GPU job with a dynamic priority.

        The job is persisted to the database and also pushed to a Redis sorted set
        keyed by gpu_id. The sorted set is ordered by -priority then by queued time,
        so workers can pop the next job in O(log n) without scanning the table.
        """
        job = GPUJobQueue(
            gpu_id=gpu_id,
            client_id=client_id,
            priority=priority,
            payload=payload,
            status=GPUJobStatus.QUEUED,
        )
        self.session.add(job)
        await self.session.commit()
        await self.session.refresh(job)
        try:
            redis = _redis()
            await redis.zadd(
                _gpu_queue_key(gpu_id),
                {_gpu_queue_member(job): -priority},
            )
        except _OPS_ERRORS as e:
            logger.warning("Failed to mirror GPU job to Redis queue: %s", e)
        return job

    async def _claim_job(self, job_id: str) -> GPUJobQueue | None:
        """Atomically mark one queued job RUNNING (#3724).

        The claim is a conditional UPDATE — ``status='queued'`` sits in the
        WHERE clause, so exactly one concurrent caller gets rowcount 1.
        SQLite drops ``FOR UPDATE``, which is why the old select-then-write
        could hand the same job to two workers.
        """
        stmt = (
            sa_update(GPUJobQueue)
            .where(GPUJobQueue.id == job_id, GPUJobQueue.status == GPUJobStatus.QUEUED)
            .values(status=GPUJobStatus.RUNNING, started_at=datetime.now(UTC))
        )
        result = await self.session.execute(stmt)
        await self.session.commit()
        if result.rowcount != 1:
            await self.session.rollback()
            return None
        job = await self.session.get(GPUJobQueue, job_id)
        if job is not None:
            # Core UPDATE bypasses the identity map — reload so callers see
            # RUNNING, not a stale QUEUED instance.
            await self.session.refresh(job)
        return job

    async def _cas_terminal(self, job_id: str, from_statuses: tuple[GPUJobStatus, ...], to_status: GPUJobStatus) -> int:
        """Conditional UPDATE for a terminal transition (#4402).

        SQLite drops ``FOR UPDATE``, so the old select-then-write let a sweep
        or cancel interleave with a completion and overwrite the terminal
        state. The status predicate in the UPDATE's WHERE makes the
        transition atomic on every dialect — rowcount 1 means this caller
        won the race, 0 means the row moved on (or never existed).
        """
        stmt = (
            sa_update(GPUJobQueue)
            .where(GPUJobQueue.id == job_id, col(GPUJobQueue.status).in_(from_statuses))
            .values(status=to_status, completed_at=datetime.now(UTC))
        )
        result = await self.session.execute(stmt)
        await self.session.commit()
        rowcount = int(result.rowcount)
        if rowcount != 1:
            await self.session.rollback()
        return rowcount

    async def _transitioned_job(self, job_id: str) -> GPUJobQueue | None:
        """Reload after a won CAS — the core UPDATE bypasses the identity map."""
        job = await self.session.get(GPUJobQueue, job_id)
        if job is not None:
            await self.session.refresh(job)
        return job

    async def get_next_queued_job(self, gpu_id: str) -> GPUJobQueue | None:
        """Claim the highest-priority queued row from the database, not the Redis mirror."""
        await self._sweep_stale_running_jobs(gpu_id)
        while True:
            stmt = (
                select(GPUJobQueue.id)
                .where(GPUJobQueue.gpu_id == gpu_id, GPUJobQueue.status == GPUJobStatus.QUEUED)
                .order_by(GPUJobQueue.priority.desc(), GPUJobQueue.created_at.asc())  # type: ignore[attr-defined]
                .limit(1)
            )
            job_id = (await self.session.execute(stmt)).scalar_one_or_none()
            if job_id is None:
                return None
            job = await self._claim_job(job_id)
            if job is not None:
                await self._remove_queue_mirror(job)
                return job

    async def _remove_queue_mirror(self, job: GPUJobQueue) -> None:
        try:
            redis = _redis()
            await redis.zrem(_gpu_queue_key(job.gpu_id), _gpu_queue_member(job))
        except _OPS_ERRORS as exc:
            logger.warning("Failed to remove claimed GPU job from Redis mirror: %s", exc)

    async def complete_job(self, job_id: str) -> GPUJobQueue | None:
        """Mark a running GPU job as completed.

        Only RUNNING -> COMPLETED is a legal transition (mirroring the
        QUEUED guard in get_next_queued_job): a QUEUED job must not be
        "completed" without executing, and a terminal job (COMPLETED /
        CANCELLED) must not be resurrected. Raises JobStateError when the
        job exists but is not RUNNING; returns None when no such job exists.
        """
        if await self._cas_terminal(job_id, (GPUJobStatus.RUNNING,), GPUJobStatus.COMPLETED) == 1:
            return await self._transitioned_job(job_id)
        job = await self.session.get(GPUJobQueue, job_id)
        if job is None:
            return None
        raise JobStateError(f"job {job.id} is {job.status.value}, not running")

    async def fail_job(self, job_id: str) -> GPUJobQueue | None:
        """Mark a running GPU job as failed (#3726).

        Only RUNNING -> FAILED is legal: a QUEUED job never started and a
        terminal job must not be resurrected. Raises JobStateError when the
        job exists but is not RUNNING; returns None when no such job exists.
        """
        if await self._cas_terminal(job_id, (GPUJobStatus.RUNNING,), GPUJobStatus.FAILED) == 1:
            return await self._transitioned_job(job_id)
        job = await self.session.get(GPUJobQueue, job_id)
        if job is None:
            return None
        raise JobStateError(f"job {job.id} is {job.status.value}, not running")

    async def cancel_job(self, job_id: str) -> GPUJobQueue | None:
        """Cancel a queued or running GPU job (#3726).

        QUEUED -> CANCELLED is immediate; RUNNING -> CANCELLED is advisory
        (the worker is expected to stop — the service cannot kill it). A
        terminal job cannot be cancelled. Raises JobStateError for terminal
        jobs; returns None when no such job exists.
        """
        if await self._cas_terminal(job_id, (GPUJobStatus.QUEUED, GPUJobStatus.RUNNING), GPUJobStatus.CANCELLED) == 1:
            return await self._transitioned_job(job_id)
        job = await self.session.get(GPUJobQueue, job_id)
        if job is None:
            return None
        raise JobStateError(f"job {job.id} is already {job.status.value}")

    async def _sweep_stale_running_jobs(self, gpu_id: str) -> int:
        """Fail RUNNING jobs for ``gpu_id`` whose ``started_at`` is older than
        ``settings.gpu_job_timeout_seconds`` (#3726).

        A worker that dies mid-job leaves the row RUNNING forever; the next
        dequeue for that GPU fails the stale rows so they reach a terminal
        state instead of blocking nothing but lying about liveness.
        """
        cutoff = datetime.now(UTC).timestamp() - settings.gpu_job_timeout_seconds
        stmt = select(GPUJobQueue).where(
            GPUJobQueue.gpu_id == gpu_id,
            GPUJobQueue.status == GPUJobStatus.RUNNING,
        )
        result = await self.session.execute(stmt)
        swept = 0
        for job in result.scalars().all():
            started = job.started_at
            if started is None:
                continue
            if started.tzinfo is None:
                started_ts = started.replace(tzinfo=UTC).timestamp()
            else:
                started_ts = started.timestamp()
            if started_ts < cutoff:
                # #4402: CAS the terminal write — a completion or cancel that
                # landed between the SELECT and now keeps its state.
                swept += await self._cas_terminal(job.id, (GPUJobStatus.RUNNING,), GPUJobStatus.FAILED)
        return swept

    async def list_queued_jobs(self, gpu_id: str, status: str | None = None, limit: int = 100) -> list[GPUJobQueue]:
        """List GPU jobs for a GPU, optionally filtered by status, sorted by priority."""
        limit = max(1, min(limit, 500))
        stmt = select(GPUJobQueue).where(GPUJobQueue.gpu_id == gpu_id)
        if status:
            stmt = stmt.where(GPUJobQueue.status == status)
        stmt = stmt.order_by(GPUJobQueue.priority.desc(), GPUJobQueue.created_at.asc()).limit(limit)  # type: ignore[attr-defined]
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
