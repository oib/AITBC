"""#3474: registry mutations must persist before committing memory.

``AgentRegistry`` mutated ``self.agents``/indexes under the lock, released
it, THEN wrote Redis — a failed save returned False/error while memory kept
the new state: a failed rotation left the new binding live in memory (old
key's websocket still open, 500 to the caller) and the old compromised
binding came back on restart; register/unregister split the same way.

Pins: failed saves leave memory untouched for register, identity rotation,
unregister, status update and heartbeat; the Redis write happens while the
agent is still absent from memory (persist-before-commit ordering); and a
failed rotation still disconnects the old key's websocket.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from redis.exceptions import RedisError  # noqa: E402

from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentInfo,
    AgentRegistry,
    AgentStatus,
    create_agent_info,
)


class _ScriptedRedis:
    """Async Redis stand-in whose set/delete can be armed to fail, and which
    records whether the agent was already in memory when the write ran."""

    def __init__(self, registry: AgentRegistry) -> None:
        self.registry = registry
        self.store: dict[str, str] = {}
        self.fail_set = False
        self.fail_delete = False
        self.memory_state_at_set: list[bool] = []

    async def set(self, key: str, value: str, ex=None, nx: bool = False):
        if self.fail_set:
            raise RedisError("redis down")
        if key.startswith("agent:"):
            agent_id = key[len("agent:") :]
            self.memory_state_at_set.append(agent_id in self.registry.agents)
        self.store[key] = value
        return True

    async def delete(self, key: str) -> None:
        if self.fail_delete:
            raise RedisError("redis down")
        self.store.pop(key, None)

    async def publish(self, *args, **kwargs):
        return 1

    async def aclose(self):
        return None


def _agent(agent_id: str = "agent-1") -> AgentInfo:
    return create_agent_info(
        agent_id=agent_id,
        agent_type="worker",
        capabilities=["gpu"],
        services=["inference"],
        endpoints={"http": "http://127.0.0.1:9000"},
    )


@pytest.fixture
def registry() -> AgentRegistry:
    return AgentRegistry()


@pytest.fixture
def redis(registry) -> _ScriptedRedis:
    fake = _ScriptedRedis(registry)
    registry.redis_client = fake
    return fake


class TestRegisterPersistFirst:
    async def test_failed_save_leaves_memory_untouched(self, registry, redis):
        redis.fail_set = True
        assert await registry.register_agent(_agent()) is False
        assert "agent-1" not in registry.agents
        assert registry.service_index == {}
        assert registry.capability_index == {}
        assert registry.type_index == {}

    async def test_success_commits_after_persist(self, registry, redis):
        assert await registry.register_agent(_agent()) is True
        assert "agent:agent-1" in redis.store
        assert "agent-1" in registry.agents
        # persist-before-commit: at Redis-write time the agent was not yet
        # in memory — an older snapshot can never overwrite a newer one.
        assert redis.memory_state_at_set == [False]


class TestIdentityRotationPersistFirst:
    async def test_failed_save_keeps_old_binding(self, registry, redis):
        await registry.register_agent(_agent())
        agent = registry.agents["agent-1"]
        agent.identity_address = "0x" + "11" * 20
        agent.registered_proof = "old-proof"

        redis.fail_set = True
        result = await registry.update_agent_identity(
            "agent-1", "0x" + "22" * 20, "new-proof", expected_old_address="0x" + "11" * 20
        )
        assert result == "error"
        # memory must still hold the OLD binding — no live-in-memory rotation
        assert agent.identity_address == "0x" + "11" * 20
        assert agent.registered_proof == "old-proof"

    async def test_success_swaps_binding(self, registry, redis):
        await registry.register_agent(_agent())
        agent = registry.agents["agent-1"]
        agent.identity_address = "0x" + "11" * 20

        result = await registry.update_agent_identity(
            "agent-1", "0x" + "22" * 20, "new-proof", expected_old_address="0x" + "11" * 20
        )
        assert result == "updated"
        assert agent.identity_address == "0x" + "22" * 20
        # the durable copy carries the NEW binding
        import json

        stored = json.loads(redis.store["agent:agent-1"])
        assert stored["identity_address"] == "0x" + "22" * 20


class TestUnregisterPersistFirst:
    async def test_failed_delete_keeps_agent_in_memory(self, registry, redis):
        await registry.register_agent(_agent())
        redis.fail_delete = True
        assert await registry.unregister_agent("agent-1") is False
        assert "agent-1" in registry.agents
        assert "agent-1" in registry.service_index["inference"]

    async def test_success_removes_memory_and_record(self, registry, redis):
        await registry.register_agent(_agent())
        assert await registry.unregister_agent("agent-1") is True
        assert "agent-1" not in registry.agents
        assert "agent:agent-1" not in redis.store


class TestStatusMutatorsPersistFirst:
    async def test_failed_status_save_keeps_old_status(self, registry, redis):
        await registry.register_agent(_agent())
        old_status = registry.agents["agent-1"].status
        old_heartbeat = registry.agents["agent-1"].last_heartbeat

        redis.fail_set = True
        assert await registry.update_agent_status("agent-1", AgentStatus.BUSY, {"cpu": 0.9}) is False
        agent = registry.agents["agent-1"]
        assert agent.status == old_status
        assert agent.last_heartbeat == old_heartbeat
        assert agent.load_metrics == {}

    async def test_failed_inactive_save_keeps_status(self, registry, redis):
        await registry.register_agent(_agent())
        redis.fail_set = True
        assert await registry.mark_agent_inactive("agent-1") is False
        assert registry.agents["agent-1"].status == AgentStatus.ACTIVE

    async def test_failed_heartbeat_save_keeps_heartbeat(self, registry, redis):
        await registry.register_agent(_agent())
        old_heartbeat = registry.agents["agent-1"].last_heartbeat
        redis.fail_set = True
        assert await registry.update_agent_heartbeat("agent-1") is False
        assert registry.agents["agent-1"].last_heartbeat == old_heartbeat

    async def test_successful_status_update_still_works(self, registry, redis):
        await registry.register_agent(_agent())
        assert await registry.update_agent_status("agent-1", AgentStatus.BUSY, {"cpu": 0.5}) is True
        agent = registry.agents["agent-1"]
        assert agent.status == AgentStatus.BUSY
        assert agent.load_metrics == {"cpu": 0.5}


# --- router level: a failed rotation still drops the old key's websocket ---

pytest.importorskip("eth_account", reason="wallet-login tests need eth-account")

from eth_account import Account  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.routers import agents as agents_router  # noqa: E402
from agent_app.routers import agent_auth as agent_auth_router  # noqa: E402
from agent_app.services import agent_auth as agent_auth_svc  # noqa: E402
from agent_app.services import nonce_store  # noqa: E402
from aitbc.crypto.agent_envelope import (  # noqa: E402
    identity_claim,
    rotation_claim,
    sign_identity_claim,
    sign_rotation_claim,
)

_ROT_KEY = "0x" + "42" * 32
_ROT_ACCOUNT = Account.from_key(_ROT_KEY)
_ROT_NEW_KEY = "0x" + "43" * 32
_ROT_NEW_ACCOUNT = Account.from_key(_ROT_NEW_KEY)
_ROT_CHAIN = "ait-test-chain"


@pytest.fixture(autouse=True)
def _clear_nonce_store():
    nonce_store.get_nonce_store()._memory.clear()
    yield
    nonce_store.get_nonce_store()._memory.clear()


@pytest.fixture
def rot_client(monkeypatch):
    registry = AgentRegistry()
    fake_redis = _ScriptedRedis(registry)
    registry.redis_client = fake_redis
    app = FastAPI()
    app.include_router(agents_router.router, prefix="/v1")
    app.include_router(agent_auth_router.router)
    fake_state = MagicMock(agent_registry=registry, message_storage=MagicMock())
    for module in (agents_router, agent_auth_router, agent_auth_svc):
        monkeypatch.setattr(module, "state", fake_state)
    return TestClient(app), registry, fake_redis


def _reg_nonce(client: TestClient, agent_id: str) -> str:
    resp = client.get(f"/v1/agents/nonce?agent_id={agent_id}")
    assert resp.status_code == 200
    return resp.json()["nonce"]


def _register_rot(client: TestClient, agent_id: str) -> None:
    nonce = _reg_nonce(client, agent_id)
    registered_at = datetime.now(UTC).isoformat()
    claim = identity_claim(
        agent_id=agent_id,
        identity_address=_ROT_ACCOUNT.address,
        chain_id=_ROT_CHAIN,
        nonce=nonce,
        registered_at=registered_at,
    )
    resp = client.post(
        "/v1/agents/register",
        json={
            "agent_id": agent_id,
            "agent_type": "worker",
            "identity_address": _ROT_ACCOUNT.address,
            "identity_proof": sign_identity_claim(claim, _ROT_ACCOUNT.key.hex()),
            "identity_nonce": nonce,
            "registered_at": registered_at,
            "chain_id": _ROT_CHAIN,
        },
    )
    assert resp.status_code == 200, resp.text


def _rotate_req(client: TestClient, agent_id: str):
    nonce = _reg_nonce(client, agent_id)
    rotation_ts = datetime.now(UTC).isoformat()
    registered_at = datetime.now(UTC).isoformat()
    new_claim = identity_claim(
        agent_id=agent_id,
        identity_address=_ROT_NEW_ACCOUNT.address,
        chain_id=_ROT_CHAIN,
        nonce=nonce,
        registered_at=registered_at,
    )
    rot_claim = rotation_claim(
        agent_id=agent_id,
        old_address=_ROT_ACCOUNT.address,
        new_address=_ROT_NEW_ACCOUNT.address,
        timestamp=rotation_ts,
    )
    return client.put(
        f"/v1/agents/{agent_id}/identity",
        json={
            "new_address": _ROT_NEW_ACCOUNT.address,
            "new_proof": sign_identity_claim(new_claim, _ROT_NEW_ACCOUNT.key.hex()),
            "rotation_proof": sign_rotation_claim(rot_claim, _ROT_ACCOUNT.key.hex()),
            "identity_nonce": nonce,
            "registered_at": registered_at,
            "rotation_timestamp": rotation_ts,
            "chain_id": _ROT_CHAIN,
        },
    )


class TestRotationFailureDisconnectsOldKey:
    def test_failed_rotation_500_and_old_ws_disconnected(self, rot_client, monkeypatch):
        client, registry, fake_redis = rot_client
        _register_rot(client, "rot-agent")

        disconnect = AsyncMock()
        monkeypatch.setattr(
            "agent_app.websocket.get_connection_manager",
            lambda: MagicMock(disconnect=disconnect),
        )
        fake_redis.fail_set = True

        resp = _rotate_req(client, "rot-agent")
        assert resp.status_code == 500
        # persist-first: the binding did NOT rotate in memory either
        agent = registry.agents["rot-agent"]
        assert agent.identity_address == _ROT_ACCOUNT.address
        # ...but the compromised key's websocket is still dropped
        disconnect.assert_awaited_once_with("rot-agent")

    def test_successful_rotation_still_disconnects(self, rot_client, monkeypatch):
        client, registry, _fake = rot_client
        _register_rot(client, "rot-agent-2")

        disconnect = AsyncMock()
        monkeypatch.setattr(
            "agent_app.websocket.get_connection_manager",
            lambda: MagicMock(disconnect=disconnect),
        )
        resp = _rotate_req(client, "rot-agent-2")
        assert resp.status_code == 200, resp.text
        assert registry.agents["rot-agent-2"].identity_address == _ROT_NEW_ACCOUNT.address
        disconnect.assert_awaited_once_with("rot-agent-2")
