"""#3484 pins — heartbeat reaper must not stamp last_heartbeat=now.

The reaper marked stale agents INACTIVE via ``update_agent_status``, which
stamps ``last_heartbeat = now`` and recomputes health with that fresh
heartbeat: retention restarted at reap time, reads reported the dead agent
as just-seen, INACTIVE agents carried a full-heartbeat health score, and
agents reloaded at startup stayed assignable for up to heartbeat_interval.
"""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentRegistry,
    AgentStatus,
    create_agent_info,
)

MAX_AGE = 60


@pytest.fixture
def registry():
    return AgentRegistry(max_heartbeat_age=MAX_AGE)


def _stale_agent(agent_id: str, age_seconds: int):
    agent = create_agent_info(
        agent_id=agent_id,
        agent_type="worker",
        capabilities=["compute"],
        services=[],
        endpoints={},
    )
    agent.last_heartbeat = datetime.now(UTC) - timedelta(seconds=age_seconds)
    return agent


async def _seed(registry: AgentRegistry, agent_id: str, age_seconds: int):
    agent = _stale_agent(agent_id, age_seconds)
    registry.agents[agent_id] = agent
    registry._update_indexes(agent)
    return agent


# --- mark_agent_inactive keeps the real heartbeat ------------------------


@pytest.mark.asyncio
async def test_mark_inactive_preserves_last_heartbeat(registry):
    agent = await _seed(registry, "dead-1", MAX_AGE + 100)
    stale_heartbeat = agent.last_heartbeat

    assert await registry.mark_agent_inactive("dead-1") is True

    stored = registry.get_agent_by_id("dead-1")
    assert stored.status == AgentStatus.INACTIVE
    assert stored.last_heartbeat == stale_heartbeat
    # Health reflects the real (stale) heartbeat, not a fresh stamp:
    # heartbeat_age > max_heartbeat_age -> -0.5 penalty.
    assert stored.health_score < 1.0


@pytest.mark.asyncio
async def test_update_agent_status_still_stamps_heartbeat(registry):
    """Caller-driven status changes keep the sign-of-life stamp — only the
    reaper path changed."""
    await _seed(registry, "live-1", MAX_AGE + 100)

    assert await registry.update_agent_status("live-1", AgentStatus.BUSY) is True

    stored = registry.get_agent_by_id("live-1")
    assert stored.status == AgentStatus.BUSY
    assert (datetime.now(UTC) - stored.last_heartbeat).total_seconds() < 5


# --- reaper uses the non-stamping path ------------------------------------


@pytest.mark.asyncio
async def test_heartbeat_monitor_marks_inactive_without_restamping(registry, monkeypatch):
    agent = await _seed(registry, "dead-2", MAX_AGE + 100)
    stale_heartbeat = agent.last_heartbeat

    calls = 0

    async def fake_sleep(_seconds):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    # update_agent_status must NOT be the reaper's path anymore.
    async def _forbidden(*a, **k):  # pragma: no cover - guard
        raise AssertionError("reaper must not stamp heartbeat via update_agent_status")

    monkeypatch.setattr(registry, "update_agent_status", _forbidden)

    with pytest.raises(asyncio.CancelledError):
        await registry._heartbeat_monitor()

    stored = registry.get_agent_by_id("dead-2")
    assert stored.status == AgentStatus.INACTIVE
    assert stored.last_heartbeat == stale_heartbeat


@pytest.mark.asyncio
async def test_heartbeat_monitor_leaves_fresh_agent_alone(registry, monkeypatch):
    fresh = _stale_agent("live-2", 5)
    registry.agents["live-2"] = fresh
    registry._update_indexes(fresh)

    calls = 0

    async def fake_sleep(_seconds):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await registry._heartbeat_monitor()

    assert registry.get_agent_by_id("live-2").status == AgentStatus.ACTIVE


# --- startup reload marks stale records INACTIVE immediately ---------------


class _FakeRedis:
    def __init__(self, records: dict[str, dict]):
        self._records = records

    async def scan_iter(self, _pattern):
        for key in self._records:
            yield key

    async def get(self, key):
        record = self._records.get(key)
        return json.dumps(record) if record is not None else None

    async def set(self, *a, **k):  # pragma: no cover - persistence stub
        return True


@pytest.mark.asyncio
async def test_reload_marks_stale_heartbeat_inactive(registry):
    stale = _stale_agent("dead-3", MAX_AGE + 500)
    stale.status = AgentStatus.ACTIVE
    fresh = _stale_agent("live-3", 5)
    already_inactive = _stale_agent("dead-4", MAX_AGE + 500)
    already_inactive.status = AgentStatus.INACTIVE

    registry.redis_client = _FakeRedis(
        {
            "agent:dead-3": json.loads(json.dumps(stale.to_dict())),
            "agent:live-3": json.loads(json.dumps(fresh.to_dict())),
            "agent:dead-4": json.loads(json.dumps(already_inactive.to_dict())),
        }
    )

    await registry._load_agents_from_redis()

    reloaded_stale = registry.get_agent_by_id("dead-3")
    assert reloaded_stale.status == AgentStatus.INACTIVE
    # The real (stale) heartbeat is preserved — retention still measures
    # from the last actual beat, not from coordinator start.
    assert reloaded_stale.last_heartbeat == stale.last_heartbeat
    assert reloaded_stale.health_score < 1.0

    assert registry.get_agent_by_id("live-3").status == AgentStatus.ACTIVE
    # Already-INACTIVE records keep their status (no churn).
    assert registry.get_agent_by_id("dead-4").status == AgentStatus.INACTIVE
