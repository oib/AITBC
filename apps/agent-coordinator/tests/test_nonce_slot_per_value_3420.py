"""#3420 pins: registration/login nonces are keyed by value, not one slot
per agent_id. Before the fix ``issue_*_nonce`` stored under
``agentnonce:reg:<agent_id>`` — every anonymous ``GET /agents/nonce``
overwrote the victim's pending nonce and made register / identity
rotation / wallet login fail with 403/401. Now each issued nonce gets its
own ``<prefix>:<agent_id>:<nonce>`` key consumed by GETDEL."""

from __future__ import annotations

import pytest

from agent_app.services.nonce_store import NonceStore


class FakeAsyncRedis:
    """Minimal async redis stand-in recording real state."""

    def __init__(self):
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def getdel(self, key):
        return self.data.pop(key, None)


@pytest.fixture(params=["redis", "memory"])
def store(request, monkeypatch):
    if request.param == "redis":
        redis = FakeAsyncRedis()
        monkeypatch.setattr("agent_app.services.nonce_store._shared_redis", lambda: redis)
        s = NonceStore()
        s._redis = redis  # type: ignore[attr-defined]
        return s
    monkeypatch.setattr("agent_app.services.nonce_store._shared_redis", lambda: None)
    return NonceStore()


@pytest.mark.asyncio
async def test_second_issue_does_not_invalidate_first(store):
    """The audit repro: poll the nonce endpoint twice; the first nonce
    must still register/rotate/login."""
    first = await store.issue_registration_nonce("victim")
    await store.issue_registration_nonce("victim")  # attacker's overwrite attempt
    assert await store.consume_registration_nonce("victim", first) is True


@pytest.mark.asyncio
async def test_consuming_one_nonce_keeps_siblings_valid(store):
    n1 = await store.issue_registration_nonce("agent-1")
    n2 = await store.issue_registration_nonce("agent-1")
    n3 = await store.issue_registration_nonce("agent-1")
    assert await store.consume_registration_nonce("agent-1", n2) is True
    assert await store.consume_registration_nonce("agent-1", n1) is True
    assert await store.consume_registration_nonce("agent-1", n3) is True
    # all consumed — replay fails
    assert await store.consume_registration_nonce("agent-1", n1) is False


@pytest.mark.asyncio
async def test_login_nonces_share_the_fix(store):
    first = await store.issue_login_nonce("victim")
    await store.issue_login_nonce("victim")
    assert await store.consume_login_nonce("victim", first) is True


@pytest.mark.asyncio
async def test_nonce_not_consumable_under_other_agent(store):
    nonce = await store.issue_registration_nonce("agent-a")
    assert await store.consume_registration_nonce("agent-b", nonce) is False
    # and it is still valid for its own agent
    assert await store.consume_registration_nonce("agent-a", nonce) is True


@pytest.mark.asyncio
async def test_redis_keys_embed_the_nonce(monkeypatch):
    """Key-shape pin: a regression to one-slot-per-agent keying fails here
    even if the consume semantics happened to survive."""
    redis = FakeAsyncRedis()
    monkeypatch.setattr("agent_app.services.nonce_store._shared_redis", lambda: redis)
    store = NonceStore()
    nonce = await store.issue_registration_nonce("agent-1")
    assert f"agentnonce:reg:agent-1:{nonce}" in redis.data
    assert "agentnonce:reg:agent-1" not in redis.data
