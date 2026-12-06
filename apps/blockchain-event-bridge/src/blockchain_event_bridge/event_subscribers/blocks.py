"""Block event subscriber for gossip broker."""

import asyncio
import time
from typing import TYPE_CHECKING, Any, Protocol, cast
from collections.abc import Awaitable

from aitbc.aitbc_logging import get_logger

from ..config import Settings
from ..metrics import event_queue_size, gossip_subscribers_total
from ._resubscribe import read_gossip_with_recovery

if TYPE_CHECKING:
    from ..bridge import BlockchainEventBridge

logger = get_logger(__name__)

# Reconnect backoff for gossip connect failures (#3750): a startup broker
# error must not end the subscriber task for good — /health would keep
# reporting a dead bridge as healthy.
_RECONNECT_MIN_SECONDS = 1.0
_RECONNECT_MAX_SECONDS = 30.0


class SubscriptionProtocol(Protocol):
    async def get(self) -> dict[str, Any]: ...
    @property
    def queue(self) -> "asyncio.Queue[object]": ...
    def close(self) -> None: ...


class BlockEventSubscriber:
    """Subscribes to block events from the gossip broker."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._running = False
        self._bridge: BlockchainEventBridge | None = None
        self._subscription: SubscriptionProtocol | None = None
        self._broker: Any = None
        self._topic: str = ""
        self._metric_counted = False
        # monotonic timestamp of the last delivered block message (#3750)
        self.last_event_at: float | None = None

    def set_bridge(self, bridge: "BlockchainEventBridge") -> None:
        """Set the bridge instance for event handling."""
        self._bridge = bridge

    async def run(self) -> None:
        """Run the block event subscriber."""
        if self._running:
            logger.warning("Block event subscriber already running")
            return
        self._running = True
        logger.info("Starting block event subscriber...")
        reconnect_delay = _RECONNECT_MIN_SECONDS
        try:
            while self._running:
                if self._subscription is None:
                    try:
                        await self._connect_gossip()
                        reconnect_delay = _RECONNECT_MIN_SECONDS
                    # any connect failure retries; the subscriber must not die (#3750)
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "Block gossip connect failed: %s; retrying in %.0fs",
                            exc,
                            reconnect_delay,
                            exc_info=True,
                        )
                        await asyncio.sleep(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, _RECONNECT_MAX_SECONDS)
                        continue
                outcome = await read_gossip_with_recovery(
                    self._broker,
                    self._topic,
                    self._subscription,
                    label="Block",
                    max_queue_size=100,
                    idle_timeout=self.settings.gossip_idle_timeout_seconds,
                )
                self._subscription = outcome.subscription
                if outcome.kind == "cancelled":
                    break
                if outcome.kind == "retry":
                    continue
                await self._handle_block_message(outcome.message or {})
        finally:
            self._running = False
            if self._metric_counted:
                gossip_subscribers_total.dec()
                self._metric_counted = False
            logger.info("Block event subscriber stopped")

    async def _connect_gossip(self) -> None:
        from aitbc_chain.gossip import GossipBroker, create_backend

        # #3899: a failed resubscribe leaves _subscription None while the
        # previous broker is still alive — overwriting it here leaked the
        # broker and its redis/ws client on every retry cycle. Shut it down
        # before replacing.
        old_broker = self._broker
        if old_broker is not None:
            try:
                await old_broker.shutdown()
            # a dead broker must not block reconnect
            except Exception as exc:  # noqa: BLE001
                logger.debug("Error shutting down previous block gossip broker: %s", exc)
            self._broker = None
        backend = create_backend(self.settings.gossip_backend, broadcast_url=self.settings.gossip_broadcast_url)
        self._broker = GossipBroker(backend)
        self._topic = f"blocks.{self.settings.chain_id}" if self.settings.chain_id else "blocks"
        self._subscription = await cast(
            Awaitable[Any],
            self._broker.subscribe(self._topic, max_queue_size=100),
        )
        if not self._metric_counted:
            gossip_subscribers_total.inc()
            self._metric_counted = True
        logger.info("Successfully subscribed to %s topic", self._topic)

    async def _handle_block_message(self, block_data: dict[str, Any]) -> None:
        try:
            if self._subscription is None:
                return
            self.last_event_at = time.monotonic()
            event_queue_size.labels(topic="blocks").set(self._subscription.queue.qsize())  # ratchet: unawaited-async
            logger.info("Received block event: height=%s hash=%s", block_data.get("height"), block_data.get("hash"))
            if self._bridge:
                await self._bridge.handle_block_event(block_data)
        except Exception as e:
            logger.error("Error processing block event: %s", e, exc_info=True)
            await asyncio.sleep(1)

    async def stop(self) -> None:
        """Stop the block event subscriber (idempotent)."""
        logger.info("Stopping block event subscriber...")
        self._running = False
        subscription, self._subscription = self._subscription, None
        if subscription is not None:
            try:
                # SubscriptionProtocol.close() is synchronous
                subscription.close()  # ratchet: unawaited-async
            # close containment: shutdown must not fail on a dead handle
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring error while closing block subscription: %s", exc)
        broker, self._broker = self._broker, None
        if broker is not None:
            await broker.shutdown()
        logger.info("Block event subscriber stopped")
