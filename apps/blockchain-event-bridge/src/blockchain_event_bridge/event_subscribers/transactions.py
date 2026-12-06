"""Transaction event subscriber for gossip broker."""

import asyncio
import time
from typing import TYPE_CHECKING, Any, Protocol, cast
from collections.abc import Awaitable

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError

from ..config import Settings
from ..metrics import event_queue_size, gossip_subscribers_total
from ._resubscribe import read_gossip_with_recovery

if TYPE_CHECKING:
    from ..bridge import BlockchainEventBridge

logger = get_logger(__name__)


class _WebSocketExceptionPlaceholder(Exception):
    """Stand-in for ``websockets.exceptions.WebSocketException`` when the
    package is not importable — no websocket errors can arise then anyway."""


# Subscriber failure surface: gossip broker subscribe/queue errors (incl.
# websockets handshake failures when the ws backend is configured), aitbc
# client errors, and the event-payload data-shape errors the bridge handler
# can raise. websockets resolves lazily (#3899): the transaction subscriber
# is disabled by default, so its import cost should not be paid at module
# load on every service start.
_OPS_ERRORS_BASE = (
    AITBCError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)

_OPS_ERRORS: tuple[type[BaseException], ...] | None = None


def _ops_errors() -> tuple[type[BaseException], ...]:
    """The handler's except-tuple, resolved on first handled exception."""
    global _OPS_ERRORS
    if _OPS_ERRORS is None:
        ws_exception: type[BaseException] = _WebSocketExceptionPlaceholder
        try:
            from websockets.exceptions import WebSocketException

            ws_exception = WebSocketException
        except ImportError:
            pass
        _OPS_ERRORS = (ws_exception,) + _OPS_ERRORS_BASE
    return _OPS_ERRORS


# Reconnect backoff for gossip connect failures (#3750).
_RECONNECT_MIN_SECONDS = 1.0
_RECONNECT_MAX_SECONDS = 30.0


class SubscriptionProtocol(Protocol):
    async def get(self) -> dict[str, Any]: ...
    @property
    def queue(self) -> "asyncio.Queue[object]": ...
    def close(self) -> None: ...


class TransactionEventSubscriber:
    """Subscribes to transaction events from the gossip broker."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._running = False
        self._bridge: BlockchainEventBridge | None = None
        self._subscription: SubscriptionProtocol | None = None
        self._broker: Any = None
        self._topic: str = "transactions"
        self._metric_counted = False
        # monotonic timestamp of the last delivered transaction message (#3750)
        self.last_event_at: float | None = None

    def set_bridge(self, bridge: "BlockchainEventBridge") -> None:
        """Set the bridge instance for event handling."""
        self._bridge = bridge

    async def run(self) -> None:
        """Run the transaction event subscriber."""
        if self._running:
            logger.warning("Transaction event subscriber already running")
            return
        self._running = True
        logger.info("Starting transaction event subscriber...")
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
                            "Transaction gossip connect failed: %s; retrying in %.0fs",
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
                    label="Transaction",
                    max_queue_size=100,
                    idle_timeout=self.settings.gossip_idle_timeout_seconds,
                )
                self._subscription = outcome.subscription
                if outcome.kind == "cancelled":
                    break
                if outcome.kind == "retry":
                    continue
                await self._handle_transaction_message(outcome.message or {})
        finally:
            self._running = False
            if self._metric_counted:
                gossip_subscribers_total.dec()
                self._metric_counted = False
            logger.info("Transaction event subscriber stopped")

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
                logger.debug("Error shutting down previous transaction gossip broker: %s", exc)
            self._broker = None
        backend = create_backend(self.settings.gossip_backend, broadcast_url=self.settings.gossip_broadcast_url)
        self._broker = GossipBroker(backend)
        self._subscription = await cast(
            Awaitable[Any],
            self._broker.subscribe("transactions", max_queue_size=100),
        )
        if not self._metric_counted:
            gossip_subscribers_total.inc()
            self._metric_counted = True
        logger.info("Successfully subscribed to transactions topic")

    async def _handle_transaction_message(self, tx_data: dict[str, Any]) -> None:
        try:
            if self._subscription is None:
                return
            self.last_event_at = time.monotonic()
            event_queue_size.labels(topic="transactions").set(self._subscription.queue.qsize())  # ratchet: unawaited-async
            logger.info("Received transaction event: hash=%s", tx_data.get("hash"))
            if self._bridge:
                await self._bridge.handle_transaction_event(tx_data)
        except _ops_errors() as e:
            logger.error("Error processing transaction event: %s", e, exc_info=True)
            await asyncio.sleep(1)

    async def stop(self) -> None:
        """Stop the transaction event subscriber (idempotent)."""
        logger.info("Stopping transaction event subscriber...")
        self._running = False
        subscription, self._subscription = self._subscription, None
        if subscription is not None:
            try:
                # SubscriptionProtocol.close() is synchronous
                subscription.close()  # ratchet: unawaited-async
            # close containment: shutdown must not fail on a dead handle
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring error while closing transaction subscription: %s", exc)
        broker, self._broker = self._broker, None
        if broker is not None:
            await broker.shutdown()
        logger.info("Transaction event subscriber stopped")
