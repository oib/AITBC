"""Pins for #3281 — offer subscription never recovers after a Redis drop.

Three defects:
1. A dead Redis listener still looked connected, so ``_attempt_reconnect``
   early-returned forever (chain stuck in ``polling_fallback``).
2. A successful reconnect swapped in a queue the running subscribe loop
   never read — status said ``subscribed`` while events were lost.
3. ``GossipClient.start()`` marked the client started even when Redis was
   down, so the in-memory fallback was permanent — no retry path existed.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "apps" / "trading" / "src"))

from trading_service.services.gossip_client import GossipClient, GossipSubscription  # noqa: E402
from trading_service.services.offer_subscription_service import OfferSubscriptionService  # noqa: E402
from aitbc.trading.subscription_types import OfferEvent, SubscriptionStatus  # noqa: E402


class _FakeGossipClient:
    """Minimal stand-in for GossipClient with controllable liveness."""

    def __init__(self, using_redis: bool = True) -> None:
        self.started = True
        self._using_redis = using_redis
        self.subscriptions: list[GossipSubscription] = []
        self.retry_calls = 0
        self.listener_task: asyncio.Task | None = None

    @property
    def using_redis(self) -> bool:
        return self._using_redis

    async def start(self) -> None:
        self.started = True

    async def retry_backend(self) -> None:
        self.retry_calls += 1

    async def subscribe(self, topic: str, max_queue_size: int = 100) -> GossipSubscription:
        sub = GossipSubscription(topic, asyncio.Queue(), lambda: None, listener_task=self.listener_task)
        self.subscriptions.append(sub)
        return sub


def _svc(client: _FakeGossipClient) -> OfferSubscriptionService:
    svc = OfferSubscriptionService(gossip_client=client)
    svc._running = True
    return svc


def _done_task() -> asyncio.Task:
    async def _noop() -> None:
        return None

    return asyncio.ensure_future(_noop())


@pytest.mark.asyncio
async def test_dead_listener_is_resubscribed() -> None:
    client = _FakeGossipClient()
    dead = _done_task()
    await dead  # let it finish -> done()
    client.listener_task = dead
    svc = _svc(client)
    svc._chain_status["c1"] = SubscriptionStatus.POLLING_FALLBACK
    old = GossipSubscription("offers.c1", asyncio.Queue(), lambda: None, listener_task=dead)
    svc._gossip_subscriptions["c1"] = old

    await svc._attempt_reconnect("c1")

    assert len(client.subscriptions) == 1, "dead listener must trigger a resubscribe"
    assert svc._gossip_subscriptions["c1"] is client.subscriptions[0]


@pytest.mark.asyncio
async def test_live_listener_is_not_resubscribed() -> None:
    client = _FakeGossipClient()
    live = asyncio.ensure_future(asyncio.sleep(60))
    client.listener_task = live
    svc = _svc(client)
    svc._chain_status["c1"] = SubscriptionStatus.SUBSCRIBED
    svc._gossip_subscriptions["c1"] = GossipSubscription("offers.c1", asyncio.Queue(), lambda: None, listener_task=live)

    await svc._attempt_reconnect("c1")

    assert client.subscriptions == [], "live listener must not be resubscribed"
    live.cancel()


@pytest.mark.asyncio
async def test_memory_backed_sub_is_upgraded_when_redis_returns() -> None:
    """Mem-backed GossipSubscription (listener_task=None) while using_redis
    must be replaced by a real Redis subscription."""
    client = _FakeGossipClient()
    svc = _svc(client)
    svc._chain_status["c1"] = SubscriptionStatus.POLLING_FALLBACK
    svc._gossip_subscriptions["c1"] = GossipSubscription("offers.c1", asyncio.Queue(), lambda: None)

    await svc._attempt_reconnect("c1")

    assert len(client.subscriptions) == 1


@pytest.mark.asyncio
async def test_attempt_reconnect_retries_backend() -> None:
    client = _FakeGossipClient()
    svc = _svc(client)
    svc._chain_status["c1"] = SubscriptionStatus.POLLING_FALLBACK
    await svc._attempt_reconnect("c1")
    assert client.retry_calls == 1


@pytest.mark.asyncio
async def test_loop_reads_current_subscription_after_swap() -> None:
    """Defect 2: after reconnect swaps the subscription, the loop's queue
    resolution must return the NEW queue, not the captured one."""
    client = _FakeGossipClient()
    svc = _svc(client)
    old_queue: asyncio.Queue = asyncio.Queue()
    svc._gossip_subscriptions["c1"] = GossipSubscription("offers.c1", old_queue, lambda: None)

    await svc._attempt_reconnect("c1")
    new_sub = client.subscriptions[0]

    current = svc._current_queue("c1", old_queue)
    assert current is new_sub.queue
    assert current is not old_queue

    # And an event pushed to the new queue is what the loop would read.
    event = OfferEvent(event_type="updated", offer_id="o1", chain_id="c1", timestamp="2026-01-01T00:00:00+00:00")
    new_sub.queue.put_nowait(event)
    assert await asyncio.wait_for(current.get(), timeout=1) is event


@pytest.mark.asyncio
async def test_gossip_client_retry_backend_reconnects() -> None:
    client = GossipClient(backend="broadcast", redis_url="redis://unused:6379")
    client._started = True
    assert client.using_redis is False

    class _FakeRedis:
        def __init__(self, **kwargs):
            pass

        async def ping(self):
            return True

        async def aclose(self):
            pass

    import redis.asyncio as aioredis

    orig = aioredis.Redis.from_url
    aioredis.Redis.from_url = staticmethod(lambda *a, **k: _FakeRedis())
    try:
        await client.retry_backend()
    finally:
        aioredis.Redis.from_url = orig
    assert client.using_redis is True


@pytest.mark.asyncio
async def test_gossip_client_retry_backend_swallows_failure() -> None:
    client = GossipClient(backend="broadcast", redis_url="redis://unused:6379")
    client._started = True

    class _Boom:
        def __init__(self, **kwargs):
            raise ConnectionError("redis down")

    import redis.asyncio as aioredis

    orig = aioredis.Redis.from_url
    aioredis.Redis.from_url = staticmethod(lambda *a, **k: _Boom())
    try:
        await client.retry_backend()  # must not raise
    finally:
        aioredis.Redis.from_url = orig
    assert client.using_redis is False


def test_gossip_subscription_alive_tracks_listener_task() -> None:
    async def _run() -> None:
        t = asyncio.ensure_future(asyncio.sleep(60))
        sub = GossipSubscription("t", asyncio.Queue(), lambda: None, listener_task=t)
        assert sub.alive is True
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        assert sub.alive is False
        mem = GossipSubscription("t", asyncio.Queue(), lambda: None)
        assert mem.listener_task is None
        assert mem.alive is True

    asyncio.run(_run())
