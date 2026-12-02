r"""Offer notification service for debounced batch notifications (v0.8.2 §B4).

Maintains saved query subscriptions from WebSocket clients, matches incoming
``OfferEvent`` s against saved queries, debounces batch notifications
(collects events for ``debounce_ms`` then sends), and pushes notifications
to WebSocket subscribers.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import anyio
from websockets.exceptions import ConnectionClosed

from aitbc.async_tasks import create_task_with_logging
from aitbc.trading.subscription_types import OfferEvent, OfferNotification, OfferSubscription

logger = logging.getLogger(__name__)

# Expected failure surface for the subscriber-callback fallback below:
# arbitrary callback code raising data/OS/abort-style errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
# MEM-WS-BOUNDS-1 (#3903): upper bound on one subscriber callback invocation.
_CALLBACK_TIMEOUT_SECONDS = 10.0

_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    anyio.EndOfStream,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    ConnectionClosed,
)


class OfferNotificationService:
    r"""Manages saved query subscriptions and debounced batch notifications.

    Each WebSocket subscriber registers an ``OfferSubscription`` (saved query).
    Incoming ``OfferEvent`` s are matched against all subscriptions. Matching
    events are collected per-subscriber and flushed as ``OfferNotification``
    batches after the debounce window expires.
    """

    # #3060: bounds on the pending batch. The debounce used to cancel and
    # restart the flush timer per event, so a stream sustained faster than
    # the window starved the flush forever while _pending grew without
    # bound. The deadline now belongs to the FIRST pending event, and a
    # full batch flushes immediately instead of queueing more.
    _MAX_PENDING_EVENTS = 1000

    def __init__(self, debounce_ms: int = 1000) -> None:
        self._debounce_ms = debounce_ms
        self._subscribers: dict[str, OfferSubscription] = {}
        self._pending: dict[str, list[OfferEvent]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._notify_callbacks: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def get_subscriptions(self) -> dict[str, dict[str, Any]]:
        """Get all active subscriptions for status reporting."""
        return {
            sub_id: {
                "filters": sub.to_filters_dict(),
                "pending_events": len(self._pending.get(sub_id, [])),
            }
            for sub_id, sub in self._subscribers.items()
        }

    async def register_subscriber(
        self,
        subscriber_id: str,
        subscription: OfferSubscription,
        notify_callback: Any | None = None,
    ) -> None:
        """Register a new subscriber with a saved query."""
        async with self._lock:
            self._subscribers[subscriber_id] = subscription
            self._pending[subscriber_id] = []
            if notify_callback is not None:
                self._notify_callbacks[subscriber_id] = notify_callback
            logger.info("Registered offer subscriber %s (filters=%s)", subscriber_id, subscription.to_filters_dict())

    async def unregister_subscriber(self, subscriber_id: str) -> None:
        """Remove a subscriber and cancel pending flush."""
        async with self._lock:
            self._subscribers.pop(subscriber_id, None)
            self._pending.pop(subscriber_id, None)
            self._notify_callbacks.pop(subscriber_id, None)
            task = self._flush_tasks.pop(subscriber_id, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("Unregistered offer subscriber %s", subscriber_id)

    async def process_event(self, event: OfferEvent) -> None:
        """Process an incoming offer event against all subscriptions.

        Matching events are added to the subscriber's pending list and
        a debounce timer is started (or reset) to flush the batch.
        """
        async with self._lock:
            for sub_id, subscription in self._subscribers.items():
                if subscription.matches(event):
                    pending = self._pending.setdefault(sub_id, [])
                    pending.append(event)
                    if len(pending) >= self._MAX_PENDING_EVENTS:
                        self._flush_now(sub_id)
                    else:
                        self._start_debounce(sub_id)

    def _flush_now(self, subscriber_id: str) -> None:
        """Flush the pending batch immediately (cap hit) — cancels any
        pending debounce timer; the flush task itself is stored so
        unregister/flush_all still see it."""
        existing = self._flush_tasks.get(subscriber_id)
        if existing and not existing.done():
            existing.cancel()
        self._flush_tasks[subscriber_id] = create_task_with_logging(
            self._flush_batch(subscriber_id), name=f"offer-flush-{subscriber_id}"
        )

    def _start_debounce(self, subscriber_id: str) -> None:
        """Start the flush deadline for a subscriber — the FIRST pending
        event owns it.

        #3060: later events coalesce into the batch without extending the
        deadline; resetting the timer per event let a sustained stream
        starve the flush indefinitely."""
        existing = self._flush_tasks.get(subscriber_id)
        if existing and not existing.done():
            return

        async def _flush() -> None:
            try:
                await asyncio.sleep(self._debounce_ms / 1000.0)
                await self._flush_batch(subscriber_id)
            except asyncio.CancelledError:
                pass

        self._flush_tasks[subscriber_id] = create_task_with_logging(_flush(), name=f"offer-debounce-{subscriber_id}")

    async def _flush_batch(self, subscriber_id: str) -> None:
        """Flush pending events as a batch notification to the subscriber."""
        async with self._lock:
            events = self._pending.pop(subscriber_id, [])
            if not events:
                return
            self._pending[subscriber_id] = []

        chain_id = events[0].chain_id if events else ""
        notification = OfferNotification.build(events, chain_id=chain_id)
        callback = self._notify_callbacks.get(subscriber_id)
        if callback is not None:
            try:
                result = callback(notification)
                if asyncio.iscoroutine(result):
                    # MEM-WS-BOUNDS-1 (#3903): a subscriber callback that
                    # never returns (e.g. an unbounded websocket send) must
                    # not park the flush task — and its pending batch —
                    # forever.
                    await asyncio.wait_for(result, timeout=_CALLBACK_TIMEOUT_SECONDS)
            except TimeoutError:
                logger.warning("Notification callback timed out for %s", subscriber_id)
            except _OPS_ERRORS as e:
                logger.warning("Notification callback error for %s: %s", subscriber_id, e)

        # #3060: events appended while the callback was in flight missed the
        # popped batch — and because this flush task is still "not done" a
        # naive first-event-wins debounce would strand them. Drop our own
        # registration, then arm a fresh deadline for what is left.
        if self._pending.get(subscriber_id):
            self._flush_tasks.pop(subscriber_id, None)
            self._start_debounce(subscriber_id)

        logger.debug("Flushed %d events to subscriber %s", notification.batch_size, subscriber_id)

    async def flush_all(self) -> None:
        """Flush all pending batches immediately (used on shutdown)."""
        for sub_id in list(self._pending):
            task = self._flush_tasks.pop(sub_id, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await self._flush_batch(sub_id)

    async def close(self) -> None:
        """Clean up all subscribers and pending tasks."""
        await self.flush_all()
        self._subscribers.clear()
        self._pending.clear()
        self._notify_callbacks.clear()
        self._flush_tasks.clear()
