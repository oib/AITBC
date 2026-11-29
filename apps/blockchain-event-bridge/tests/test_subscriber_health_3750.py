"""Pins for #3750: dead/stale subscribers must surface in /health, connect
failures retry instead of ending the task, and idle subscriptions resubscribe."""

from __future__ import annotations

import asyncio
import sys
import time
import types
from unittest.mock import AsyncMock, Mock

import pytest

from blockchain_event_bridge.bridge import BlockchainEventBridge
from blockchain_event_bridge.config import Settings
from blockchain_event_bridge.event_subscribers._resubscribe import read_gossip_with_recovery
from blockchain_event_bridge.event_subscribers.blocks import BlockEventSubscriber


def _settings(**overrides) -> Settings:
    return Settings(
        subscribe_blocks=False,
        subscribe_transactions=False,
        subscribe_contracts=False,
        **overrides,
    )


@pytest.mark.asyncio
async def test_health_details_flags_dead_subscriber_task() -> None:
    """A subscriber task that ended must make health_details unhealthy."""
    bridge = BlockchainEventBridge(_settings())
    bridge._running = True
    bridge._started_at = time.monotonic()
    bridge.block_subscriber = Mock()
    bridge.block_subscriber.last_event_at = time.monotonic()
    task = asyncio.create_task(asyncio.sleep(0))
    await task  # finished
    bridge._subscriber_tasks["blocks"] = task
    details = bridge.health_details()
    assert details["healthy"] is False
    assert details["subscribers"]["blocks"]["alive"] is False


@pytest.mark.asyncio
async def test_health_details_flags_stale_block_stream() -> None:
    """No block event within block_event_stale_seconds -> unhealthy."""
    bridge = BlockchainEventBridge(_settings(block_event_stale_seconds=0.01))
    bridge._running = True
    bridge._started_at = time.monotonic() - 10
    bridge.block_subscriber = Mock()
    bridge.block_subscriber.last_event_at = None
    pending = asyncio.create_task(asyncio.sleep(60))
    bridge._subscriber_tasks["blocks"] = pending
    try:
        details = bridge.health_details()
        assert details["healthy"] is False
        assert details["seconds_since_last_block_event"] is None
    finally:
        pending.cancel()


@pytest.mark.asyncio
async def test_health_details_healthy_when_alive_and_fresh() -> None:
    bridge = BlockchainEventBridge(_settings(block_event_stale_seconds=300))
    bridge._running = True
    bridge._started_at = time.monotonic()
    bridge._last_block_event_at = time.monotonic()
    bridge.block_subscriber = Mock()
    bridge.block_subscriber.last_event_at = time.monotonic()
    pending = asyncio.create_task(asyncio.sleep(60))
    bridge._subscriber_tasks["blocks"] = pending
    try:
        details = bridge.health_details()
        assert details["healthy"] is True
        assert details["subscribers"]["blocks"]["alive"] is True
        assert details["seconds_since_last_block_event"] is not None
    finally:
        pending.cancel()


@pytest.mark.asyncio
async def test_health_endpoint_reports_unhealthy() -> None:
    """main.health_check must surface the unhealthy status, not always healthy."""
    import blockchain_event_bridge.main as main

    bridge = BlockchainEventBridge(_settings())
    bridge._running = True
    bridge._started_at = time.monotonic() - 1000
    bridge.block_subscriber = Mock()
    bridge.block_subscriber.last_event_at = None
    pending = asyncio.create_task(asyncio.sleep(60))
    bridge._subscriber_tasks["blocks"] = pending
    main.bridge_instance = bridge
    try:
        resp = main.health_check()
        assert resp["status"] == "unhealthy"
        assert resp["bridge_running"] is True
        assert "subscribers" in resp
    finally:
        pending.cancel()
        main.bridge_instance = None


@pytest.mark.asyncio
async def test_connect_failure_retries_instead_of_killing_task() -> None:
    """A broker connect error must not end run(); it retries with backoff."""
    subscriber = BlockEventSubscriber(_settings(gossip_backend="broadcast"))

    fake_gossip = types.ModuleType("aitbc_chain.gossip")

    def _create_backend(*a, **k):
        raise ConnectionError("redis refused")

    fake_gossip.create_backend = _create_backend
    fake_gossip.GossipBroker = Mock()
    fake_pkg = types.ModuleType("aitbc_chain")
    fake_pkg.gossip = fake_gossip
    sys.modules["aitbc_chain"] = fake_pkg
    sys.modules["aitbc_chain.gossip"] = fake_gossip
    try:
        task = asyncio.create_task(subscriber.run())
        await asyncio.sleep(1.3)  # first attempt + 1s backoff -> second attempt
        assert not task.done(), "subscriber task died on connect failure"
        assert subscriber._running is True
        await subscriber.stop()
        await asyncio.wait_for(task, timeout=5)
        assert task.done()
    finally:
        sys.modules.pop("aitbc_chain", None)
        sys.modules.pop("aitbc_chain.gossip", None)


@pytest.mark.asyncio
async def test_idle_subscription_resubscribes() -> None:
    """A get() that never returns triggers resubscribe after idle_timeout."""
    broker = AsyncMock()
    new_sub = AsyncMock()
    new_sub.get.return_value = {"height": 1}
    broker.subscribe.return_value = new_sub

    stale_sub = Mock()
    stale_sub.get = lambda: asyncio.sleep(3600)  # never delivers, never raises
    stale_sub.queue = asyncio.Queue()

    outcome = await read_gossip_with_recovery(
        broker,
        "blocks.test",
        stale_sub,
        label="Block",
        idle_timeout=0.05,
    )
    assert outcome.kind == "retry"
    assert outcome.subscription is new_sub
    broker.subscribe.assert_awaited()
