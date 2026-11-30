"""#3724: GPU queue dispatch must be a compare-and-set, not select-then-write.

SQLite drops ``SELECT ... FOR UPDATE``, so two concurrent
``POST /v1/gpu/queue/{gpu_id}/next`` calls could both read the same QUEUED
row and both mark it RUNNING — double dispatch. The claim is now a
conditional ``UPDATE ... WHERE status='queued'``; exactly one caller gets
rowcount 1 on the database-backed dispatch path.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from gpu_service.domain.gpu_market import GPUJobStatus
from gpu_service.services import edge_gpu_service as egs_mod
from gpu_service.services.edge_gpu_service import EdgeGPUService
from gpu_service.storage import engine


class _FakeRedis:
    """In-memory stand-in for the Redis sorted-set queue (same shape as
    test_service_logic's)."""

    def __init__(self) -> None:
        self.sets: dict[str, dict[str, float]] = {}

    async def zadd(self, key, mapping):
        self.sets.setdefault(key, {}).update(mapping)

    async def zpopmin(self, key, count=1):
        members = self.sets.get(key, {})
        if not members:
            return []
        ordered = sorted(members.items(), key=lambda kv: (kv[1], kv[0]))[:count]
        for member, _score in ordered:
            del members[member]
        return [(m, s) for m, s in ordered]

    async def zrem(self, key, member):
        return int(self.sets.get(key, {}).pop(member, None) is not None)

    async def aclose(self):
        return None


@pytest.fixture
def fake_redis(monkeypatch) -> _FakeRedis:
    fake = _FakeRedis()
    monkeypatch.setattr(egs_mod, "_redis", lambda: fake)
    return fake


async def _svc() -> tuple[EdgeGPUService, AsyncSession]:
    session = AsyncSession(engine, expire_on_commit=False)
    return EdgeGPUService(session), session


@pytest.mark.asyncio
async def test_claim_job_is_compare_and_set(fake_redis):
    """The second claim on the same job must lose — rowcount 0, no write."""
    svc, session = await _svc()
    job = await svc.queue_job("gpu-cas-1", "client", 5, {})
    fake_redis.sets.clear()  # mirror state is not authoritative for claims

    first = await svc._claim_job(job.id)
    assert first is not None and first.status == GPUJobStatus.RUNNING

    second = await svc._claim_job(job.id)
    assert second is None, "a claimed job must not be claimable twice"
    await session.close()


@pytest.mark.asyncio
async def test_two_workers_dispatch_each_job_once(fake_redis):
    """Two services racing /next on the same GPU must never return the same
    job — each queued job is dispatched to exactly one caller."""
    gpu_id = "gpu-cas-race"
    svc_a, session_a = await _svc()
    svc_b, session_b = await _svc()
    job1 = await svc_a.queue_job(gpu_id, "client", 9, {})
    job2 = await svc_a.queue_job(gpu_id, "client", 1, {})
    fake_redis.sets.clear()

    results = await asyncio.gather(svc_a.get_next_queued_job(gpu_id), svc_b.get_next_queued_job(gpu_id))
    ids = [j.id for j in results if j is not None]
    assert sorted(ids) == sorted([job1.id, job2.id]), f"double-dispatch or lost job: {ids}"
    assert len(set(ids)) == len(ids), "the same job was returned to two workers"
    await session_a.close()
    await session_b.close()


@pytest.mark.asyncio
async def test_stale_redis_member_cannot_redispatch(fake_redis):
    """A stale mirror member for an already-RUNNING job is ignored; database
    state, not the mirror, controls redispatch."""
    svc, session = await _svc()
    gpu_id = "gpu-cas-stale"
    job = await svc.queue_job(gpu_id, "client", 5, {})
    # Simulate the mirror lagging behind the DB: job already claimed, but a
    # stale member reappears in the sorted set.
    await svc._claim_job(job.id)
    fake_redis.sets[egs_mod._gpu_queue_key(gpu_id)] = {egs_mod._gpu_queue_member(job): -5.0}

    popped = await svc.get_next_queued_job(gpu_id)
    assert popped is None, "a RUNNING job must never be dispatched again"
    await session.close()


@pytest.mark.asyncio
async def test_next_returns_none_when_queue_drained(fake_redis):
    svc, session = await _svc()
    gpu_id = "gpu-cas-empty"
    job = await svc.queue_job(gpu_id, "client", 5, {})
    fake_redis.sets.clear()
    first = await svc.get_next_queued_job(gpu_id)
    assert first is not None and first.id == job.id
    assert await svc.get_next_queued_job(gpu_id) is None
    await session.close()
