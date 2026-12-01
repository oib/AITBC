"""Pins for #3488 — agent_discovery.py dead/misleading code removal.

The audit flagged four items, all fixed by deletion or a guard:

- ``AgentDiscoveryService`` was instantiated in lifespan but no method
  was ever called; ``handle_discovery_request`` registered agents from an
  unsigned ``DiscoveryMessage`` — an unsigned registration path waiting
  to be wired. The whole class is gone.
- ``AgentRegistry.update_agent_heartbeat`` had zero callers (the
  heartbeat route uses ``update_agent_status``, which also revives
  INACTIVE agents — different semantics). Deleted.
- ``AgentRegistry.start()`` dereferenced the optional ``redis.asyncio``
  import unconditionally — ``None.from_url`` → AttributeError at boot
  when redis is absent. Now guarded; the registry runs in memory.
- ``get_registry_stats`` reported ``last_cleanup`` as ``datetime.now()``
  — a fabricated timestamp. Field dropped.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

import agent_app.routing.agent_discovery as ad
from agent_app.routing.agent_discovery import AgentRegistry, AgentStatus, create_agent_info

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "apps/agent-coordinator/src/agent_app"


def test_discovery_service_class_deleted():
    assert not hasattr(ad, "AgentDiscoveryService")
    assert "handle_discovery_request" not in inspect.getsource(ad)


def test_update_agent_heartbeat_deleted():
    assert not hasattr(AgentRegistry, "update_agent_heartbeat")


def test_registry_stats_has_no_fabricated_last_cleanup():
    stats = AgentRegistry().get_registry_stats()
    assert "last_cleanup" not in stats
    assert stats["total_agents"] == 0


def test_state_and_lifespan_no_longer_wire_discovery_service():
    state_src = (SRC / "state.py").read_text()
    lifespan_src = (SRC / "lifespan.py").read_text()
    assert "discovery_service" not in state_src
    assert "AgentDiscoveryService(" not in lifespan_src


@pytest.mark.asyncio
async def test_start_survives_missing_redis_module(monkeypatch):
    """With redis.asyncio uninstalled, start() must not AttributeError —
    the registry runs in memory and every redis touchpoint is guarded."""
    spawned: list[str] = []

    def fake_spawn(coro, name=None):
        spawned.append(name or "?")
        coro.close()  # never awaited — avoid leaking the monitor loops
        return None

    monkeypatch.setattr(ad, "redis_client", None)
    monkeypatch.setattr(ad, "create_task_with_logging", fake_spawn)

    registry = AgentRegistry()
    await registry.start()  # pre-fix: AttributeError on None.from_url

    assert registry.redis_client is None
    assert sorted(spawned) == ["cleanup_inactive_agents", "heartbeat_monitor"]
    # In-memory operation still works with no redis client.
    agent = create_agent_info("a1", "worker", ["c"], ["s"], {"http": "http://x"})
    assert await registry.register_agent(agent)
    assert registry.get_agent_by_id("a1") is not None
    await registry.update_agent_status("a1", AgentStatus.BUSY)
    assert registry.get_agent_by_id("a1").status == AgentStatus.BUSY
