"""Pins for #3725: /next ordering is DB-sourced; failed zadds cannot starve jobs.

Before this change ``get_next_queued_job`` popped the Redis sorted set first
and only fell back to the DB when Redis was empty — a job whose ``zadd``
failed was invisible to ``/next`` while any sibling job kept the set
non-empty, so a priority-100 job could wait behind priority-1 jobs.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import gpu_service.services.edge_gpu_service as egs_mod
from gpu_service.services.edge_gpu_service import EdgeGPUService
from gpu_service.storage import engine


def _gpu_id() -> str:
    return f"test-gpu-{uuid.uuid4().hex[:8]}"


class _DeadRedis:
    """Every operation fails like an unreachable Redis."""

    async def zadd(self, *a, **k):
        raise ConnectionError("redis down")

    async def zrem(self, *a, **k):
        raise ConnectionError("redis down")

    async def zpopmin(self, *a, **k):
        raise ConnectionError("redis down")

    async def aclose(self):
        return None


class _FlakyRedis(_DeadRedis):
    """Mirrors the low-priority job; its sorted-set reads still work."""

    def __init__(self) -> None:
        self.members: dict[str, float] = {}

    async def zadd(self, key, mapping):
        if -100 in mapping.values():
            raise ConnectionError("failed to mirror high-priority job")
        self.members.update(mapping)
        return len(mapping)

    async def zpopmin(self, key, count=1):
        pairs = sorted(self.members.items(), key=lambda pair: (pair[1], pair[0]))[:count]
        for member, _score in pairs:
            del self.members[member]
        return pairs

    async def zrem(self, key, member):
        return int(self.members.pop(member, None) is not None)


@pytest.fixture
def dead_redis(monkeypatch):
    monkeypatch.setattr(egs_mod, "_redis", lambda: _DeadRedis())


@pytest.mark.asyncio
async def test_failed_zadd_does_not_starve_priority(dead_redis) -> None:
    """All zadds fail: /next must still serve highest priority first."""
    gpu_id = _gpu_id()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        svc = EdgeGPUService(session)
        low = await svc.queue_job(gpu_id, "c", 1, {})
        high = await svc.queue_job(gpu_id, "c", 100, {})

        first = await svc.get_next_queued_job(gpu_id)
        second = await svc.get_next_queued_job(gpu_id)

        assert first is not None and first.id == high.id
        assert second is not None and second.id == low.id


@pytest.mark.asyncio
async def test_unmirrored_high_priority_outranks_mirrored_low(monkeypatch) -> None:
    """Low-priority job mirrors to Redis; high-priority job's zadd fails.

    Under the old Redis-first read the high-priority row was invisible until
    the sorted set drained. DB-sourced ordering must serve it first.
    """
    gpu_id = _gpu_id()
    flaky = _FlakyRedis()
    monkeypatch.setattr(egs_mod, "_redis", lambda: flaky)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        svc = EdgeGPUService(session)
        low = await svc.queue_job(gpu_id, "c", 1, {})
        high = await svc.queue_job(gpu_id, "c", 100, {})
        low_member = egs_mod._gpu_queue_member(low)

        assert flaky.members == {low_member: -1}

        first = await svc.get_next_queued_job(gpu_id)
        assert first is not None and first.id == high.id
        assert flaky.members == {low_member: -1}

        second = await svc.get_next_queued_job(gpu_id)
        assert second is not None and second.id == low.id
        assert flaky.members == {}
