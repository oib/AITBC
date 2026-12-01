"""Defect-sweep pins for the bridge lifecycle.

#1431 — ``BlockchainEventBridge.stop()`` cancelled the subscriber tasks but
never called the subscribers' ``stop()``, leaking the broker connection and
leaving ``_running`` set so a restart could not resubscribe.
"""

from unittest.mock import AsyncMock, Mock

import pytest
from blockchain_event_bridge.bridge import BlockchainEventBridge
from blockchain_event_bridge.config import Settings


@pytest.mark.asyncio
async def test_bridge_stop_calls_each_subscriber_stop():
    """#1431: stop() must run subscriber teardown, not just cancel tasks."""
    bridge = BlockchainEventBridge(Settings())
    bridge._running = True

    block_sub = Mock()
    block_sub.stop = AsyncMock()
    tx_sub = Mock()
    tx_sub.stop = AsyncMock()
    bridge.block_subscriber = block_sub
    bridge.transaction_subscriber = tx_sub

    await bridge.stop()

    block_sub.stop.assert_awaited_once()
    tx_sub.stop.assert_awaited_once()
    assert bridge.is_running is False


@pytest.mark.asyncio
async def test_bridge_stop_survives_a_failing_subscriber():
    """One bad subscriber must not block the others' teardown."""
    bridge = BlockchainEventBridge(Settings())
    bridge._running = True

    bad = Mock()
    bad.stop = Mock(side_effect=RuntimeError("boom"))
    good = Mock()
    good.stop = AsyncMock()
    bridge.block_subscriber = bad
    bridge.transaction_subscriber = good

    await bridge.stop()

    good.stop.assert_awaited_once()
    assert bridge.is_running is False
