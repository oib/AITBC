"""#3423: agent registry records must be bounded end to end.

Registration is public (50/min per IP, 5 MB body cap) and records persist
7 days in Redis and reload at startup — unbounded fields let one client
OOM-crash-loop the 256 MB service. Pins cover:

- the registration/status/rotation request models reject oversized or
  malformed fields with 422-class ``ValidationError``;
- ``load_metrics`` is REPLACED (bounded) on status update, never merged —
  and an empty dict keeps the feed (the heartbeat route passes {});
- the registry itself refuses oversized serialized records and caps the
  total agent count, evicting the oldest *unbound* records first;
- the Redis reload skips oversized records and caps legacy load_metrics.
"""

from __future__ import annotations

import json
import math
import os
from datetime import UTC, datetime, timedelta

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from pydantic import ValidationError  # noqa: E402

from agent_app import models  # noqa: E402
from agent_app.routing import agent_discovery as ad  # noqa: E402
from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentInfo,
    AgentRegistry,
    AgentStatus,
    create_agent_info,
)


def _registration(**overrides):
    payload = {"agent_id": "agent-1", "agent_type": "worker"}
    payload.update(overrides)
    return models.AgentRegistrationRequest(**payload)


class _NullRedis:
    """Async Redis stand-in for reload/load_metrics pins."""

    def __init__(self, store: dict[str, str]) -> None:
        self.store = store

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, ex=None, nx: bool = False):
        self.store[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def publish(self, *args, **kwargs):
        return 1

    def scan_iter(self, pattern: str):
        async def _gen():
            for key in list(self.store):
                if key.startswith("agent:"):
                    yield key

        return _gen()

    async def aclose(self):
        return None


def _agent(agent_id: str = "agent-1", **overrides) -> AgentInfo:
    kwargs = {
        "agent_id": agent_id,
        "agent_type": "worker",
        "capabilities": ["gpu"],
        "services": ["inference"],
        "endpoints": {"http": "http://127.0.0.1:9000"},
    }
    kwargs.update(overrides)
    return create_agent_info(**kwargs)


# --- request-model edge bounds -------------------------------------------------


class TestRegistrationModelBounds:
    def test_minimal_registration_accepted(self):
        req = _registration()
        assert req.agent_id == "agent-1"

    def test_agent_id_pattern_and_length(self):
        for bad in ("has space", "a/b", "a:b", "a@b", "x" * 65, ""):
            with pytest.raises(ValidationError):
                _registration(agent_id=bad)
        for good in ("a", "agent-1", "a.b_c-d", "0x" + "a" * 40):
            assert _registration(agent_id=good).agent_id == good

    def test_list_count_and_item_length_bounds(self):
        with pytest.raises(ValidationError):
            _registration(capabilities=["c"] * 33)
        with pytest.raises(ValidationError):
            _registration(services=["s"] * 33)
        with pytest.raises(ValidationError):
            _registration(capabilities=["x" * 129])
        assert len(_registration(capabilities=["c"] * 32).capabilities) == 32

    def test_endpoints_bounds(self):
        with pytest.raises(ValidationError):
            _registration(endpoints={f"k{i}": "http://x" for i in range(9)})
        with pytest.raises(ValidationError):
            _registration(endpoints={"k" * 65: "http://x"})
        with pytest.raises(ValidationError):
            _registration(endpoints={"http": "u" * 513})
        assert _registration(endpoints={"http": "http://x"}).endpoints == {"http": "http://x"}

    def test_metadata_serialized_cap(self):
        with pytest.raises(ValidationError):
            _registration(metadata={"blob": "x" * (16 * 1024)})
        ok = _registration(metadata={"k": "v" * 100})
        assert ok.metadata["k"].startswith("v")

    def test_metadata_must_be_json_serializable(self):
        with pytest.raises(ValidationError):
            _registration(metadata={"bad": object()})

    def test_scalar_field_lengths(self):
        with pytest.raises(ValidationError):
            _registration(chain_id="c" * 129)
        with pytest.raises(ValidationError):
            _registration(identity_proof="p" * 513)
        with pytest.raises(ValidationError):
            _registration(identity_nonce="n" * 513)
        with pytest.raises(ValidationError):
            _registration(agent_type="t" * 65)


class TestStatusUpdateBounds:
    def _update(self, **overrides):
        payload = {"status": "busy", "load_metrics": {}}
        payload.update(overrides)
        return models.AgentStatusUpdate(**payload)

    def test_load_metrics_key_count_bound(self):
        with pytest.raises(ValidationError):
            self._update(load_metrics={f"k{i}": 1.0 for i in range(33)})
        assert len(self._update(load_metrics={f"k{i}": 1.0 for i in range(32)}).load_metrics) == 32

    def test_load_metrics_key_length_and_finite(self):
        with pytest.raises(ValidationError):
            self._update(load_metrics={"k" * 65: 1.0})
        with pytest.raises(ValidationError):
            self._update(load_metrics={"cpu": math.nan})
        with pytest.raises(ValidationError):
            self._update(load_metrics={"cpu": math.inf})
        assert self._update(load_metrics={"cpu": 0.5}).load_metrics == {"cpu": 0.5}


# --- registry behaviour --------------------------------------------------------


class TestLoadMetricsReplaceNotMerge:
    async def test_status_update_replaces_metrics(self):
        registry = AgentRegistry()
        await registry.register_agent(_agent())
        assert await registry.update_agent_status("agent-1", AgentStatus.BUSY, {"cpu": 1.0}) is True
        assert await registry.update_agent_status("agent-1", AgentStatus.ACTIVE, {"mem": 2.0}) is True
        assert registry.agents["agent-1"].load_metrics == {"mem": 2.0}

    async def test_empty_metrics_keep_existing(self):
        """The heartbeat route passes {} — it must not wipe the feed."""
        registry = AgentRegistry()
        await registry.register_agent(_agent())
        await registry.update_agent_status("agent-1", AgentStatus.BUSY, {"cpu": 1.0})
        assert await registry.update_agent_status("agent-1", AgentStatus.ACTIVE, {}) is True
        assert registry.agents["agent-1"].load_metrics == {"cpu": 1.0}

    async def test_direct_caller_metrics_capped(self):
        registry = AgentRegistry()
        await registry.register_agent(_agent())
        big = {f"k{i}": float(i) for i in range(100)}
        big["bad"] = math.nan
        big["x" * 100] = 1.0
        assert await registry.update_agent_status("agent-1", AgentStatus.BUSY, big) is True
        metrics = registry.agents["agent-1"].load_metrics
        assert len(metrics) <= ad.MAX_LOAD_METRIC_KEYS
        assert all(math.isfinite(v) for v in metrics.values())
        assert all(len(k) <= ad.MAX_LOAD_METRIC_KEY_LEN for k in metrics)


class TestRegistryRecordAndCountCaps:
    async def test_oversized_record_refused(self):
        registry = AgentRegistry()
        agent = _agent()
        agent.metadata = {"blob": "x" * (70 * 1024)}
        assert await registry.register_agent(agent) is False
        assert "agent-1" not in registry.agents

    async def test_cap_evicts_oldest_unbound(self, monkeypatch):
        monkeypatch.setattr(ad, "MAX_REGISTRY_AGENTS", 3)
        registry = AgentRegistry()
        registry.redis_client = _NullRedis({})
        # one bound record (oldest) + two unbound
        b = _agent("bound-1")
        b.identity_address = "0x" + "b" * 40
        b.registration_time = datetime.now(UTC) - timedelta(minutes=30)
        assert await registry.register_agent(b) is True
        for i, aid in enumerate(("u1", "u2")):
            u = _agent(aid)
            u.registration_time = datetime.now(UTC) - timedelta(minutes=10 - i)
            assert await registry.register_agent(u) is True
        assert len(registry.agents) == 3

        # one more registration evicts the oldest UNBOUND (u1), keeps bound
        assert await registry.register_agent(_agent("u3")) is True
        assert "u1" not in registry.agents
        assert "bound-1" in registry.agents
        assert "u2" in registry.agents
        assert "u3" in registry.agents
        assert len(registry.agents) == 3

    async def test_cap_refuses_when_all_bound(self, monkeypatch):
        monkeypatch.setattr(ad, "MAX_REGISTRY_AGENTS", 2)
        registry = AgentRegistry()
        registry.redis_client = _NullRedis({})
        for aid in ("b1", "b2"):
            agent = _agent(aid)
            agent.identity_address = "0x" + "b" * 40
            assert await registry.register_agent(agent) is True
        assert await registry.register_agent(_agent("b3")) is False
        assert "b3" not in registry.agents


class TestRedisReloadBounds:
    async def test_oversized_record_skipped_on_load(self):
        registry = AgentRegistry()
        store = {
            "agent:huge": json.dumps({**_agent("huge").to_dict(), "metadata": {"blob": "x" * (70 * 1024)}}),
            "agent:ok": json.dumps(_agent("ok").to_dict()),
            "agent:nonce": "1",
        }
        registry.redis_client = _NullRedis(store)
        await registry._load_agents_from_redis()
        assert "ok" in registry.agents
        assert "huge" not in registry.agents
        assert "nonce" not in registry.agents

    async def test_legacy_load_metrics_capped_on_load(self):
        registry = AgentRegistry()
        legacy = _agent("legacy").to_dict()
        legacy["load_metrics"] = {f"k{i}": float(i) for i in range(500)}
        store = {"agent:legacy": json.dumps(legacy)}
        registry.redis_client = _NullRedis(store)
        await registry._load_agents_from_redis()
        metrics = registry.agents["legacy"].load_metrics
        assert len(metrics) == ad.MAX_LOAD_METRIC_KEYS

    def test_from_dict_caps_load_metrics(self):
        data = _agent("direct").to_dict()
        data["load_metrics"] = {f"k{i}": 1.0 for i in range(200)}
        info = AgentInfo.from_dict(data)
        assert len(info.load_metrics) == ad.MAX_LOAD_METRIC_KEYS
