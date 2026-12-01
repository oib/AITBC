"""#3449: subscription keys must be unambiguous across (agent_id, topic) pairs.

``subscription:{agent_id}:{topic}`` collides when the boundary is ambiguous:
agent ``victim`` subscribed to topic ``t1:t2`` and agent ``victim:t1``
subscribed to topic ``t2`` produce the same Redis hash key, so one agent can
overwrite or unsubscribe-delete the other's subscription. The storage layer now
percent-encodes both parts; registration already restricts agent ids to
``[A-Za-z0-9._-]``, and the encoded key is injective for every input anyway.
"""

from __future__ import annotations

import pytest

from agent_app.storage.message_storage import MessageStorage


class _FakeRedis:
    """Minimal async Redis covering the subscription methods' commands."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.deleted: list[str] = []

    async def hset(self, key, mapping=None, *args, **kwargs):
        self.hashes.setdefault(key, {}).update(mapping or {})
        return len(mapping or {})

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def delete(self, *keys):
        for key in keys:
            self.deleted.append(key)
            self.hashes.pop(key, None)
        return len(keys)

    async def expire(self, key, ttl):
        return True

    async def sadd(self, key, *members):
        self.sets.setdefault(key, set()).update(members)
        return len(members)

    async def srem(self, key, *members):
        self.sets.get(key, set()).difference_update(members)
        return len(members)

    async def smembers(self, key):
        return set(self.sets.get(key, set()))


@pytest.fixture
def storage(tmp_path):
    s = MessageStorage(redis_url="redis://localhost:6379/0", database_url=f"sqlite:///{tmp_path}/messages.db")
    s.redis = _FakeRedis()
    return s


async def test_collision_pair_gets_distinct_keys(storage):
    """The audit's exact pair must not share a hash."""
    assert await storage.add_subscription("victim", "t1:t2", {"k": "v1"})
    assert await storage.add_subscription("victim:t1", "t2", {"k": "v2"})

    keys = set(storage.redis.hashes)
    assert len(keys) == 2


async def test_unsubscribe_does_not_delete_the_other_subscription(storage):
    await storage.add_subscription("victim", "t1:t2", {"owner": "a"})
    await storage.add_subscription("victim:t1", "t2", {"owner": "b"})

    assert await storage.remove_subscription("victim:t1", "t2")

    subs_a = await storage.get_subscriptions("victim")
    assert len(subs_a) == 1
    assert subs_a[0]["topic"] == "t1:t2"
    assert subs_a[0]["filter"] == {"owner": "a"}
    # And the deleted pair is really gone.
    assert await storage.get_subscriptions("victim:t1") == []


async def test_overwrite_cannot_cross_agents(storage):
    """Re-subscribing the colliding pair must not clobber the victim's hash."""
    await storage.add_subscription("victim", "t1:t2", {"owner": "victim"})
    await storage.add_subscription("victim:t1", "t2", {"owner": "attacker"})

    victim_subs = await storage.get_subscriptions("victim")
    assert victim_subs[0]["filter"] == {"owner": "victim"}


async def test_plain_pairs_still_roundtrip(storage):
    assert await storage.add_subscription("agent-a", "jobs", {"min_priority": "high"})
    subs = await storage.get_subscriptions("agent-a")
    assert len(subs) == 1
    assert subs[0]["topic"] == "jobs"
    assert subs[0]["filter"] == {"min_priority": "high"}
