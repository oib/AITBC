"""Offer subscription service for real-time offer sync (v0.8.2 §B3, §B18, §B19, §B20).

Subscribes to gossip topics ``offers.{chain_id}`` for each registered chain,
processes incoming ``OfferEvent`` messages, updates the OfferCache, and
forwards events to WebSocket subscribers via the notification service.

v0.10.1 §B18: Replaces the in-memory ``asyncio.Queue`` mock with an actual
Redis pub/sub subscription via :class:`GossipClient`.  Falls back to the
in-memory queue when Redis is unavailable.

v0.10.1 §B19: Integrates :class:`OfferLeaseTracker` for subscription auth.
On subscribe a lease is created in Redis; on heartbeat it is renewed; on
WebSocket receive the lease is validated.

v0.10.1 §B20: Implements automatic fallback to :class:`OfferSyncService`
polling when the gossip subscription disconnects or is silent for
``subscription_silent_threshold_multiplier`` × heartbeat interval.  A
background task periodically attempts to re-establish the gossip
subscription (every 60s) and switches back to subscription mode on
success.  All mode transitions are logged for observability.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError

from aitbc.async_tasks import create_task_with_logging
from aitbc.trading.offer_cache import OfferCache, get_offer_cache
from aitbc.trading.offer_types import OfferEventType
from aitbc.trading.subscription_types import OfferEvent, SubscriptionStatus

from ..config import settings
from .gossip_client import GossipClient, GossipSubscription
from .lease_tracker import OfferLeaseTracker, hash_lease_token

logger = logging.getLogger(__name__)

# redis is an optional dependency (lazy-imported inside the gossip/lease
# services); its error base joins the ops tuple lazily via
# _ops_error_types() (#3884) so importing redis.exceptions at module
# top does not pull the redis-py stack into every importer.

# Expected failure surface below: Redis transport errors via the
# lease/gossip services, HTTP/RPC I/O and sqlalchemy errors via the
# polling-sync path, OfferEvent decode failures, queue-full drops, and
# data-shape errors from arbitrary event callbacks. RuntimeError covers
# abort-style raises; genuine BaseExceptions (incl. asyncio.CancelledError)
# still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    SQLAlchemyError,
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the gossip/lease services lazy-import it) — resolving
    the type here keeps the redis-py stack out of this module's import
    graph (#3884). Import failure degrades to the base tuple, matching an
    environment without redis installed.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (RedisError,)
    return _ops_error_types_cache


class OfferSubscriptionService:
    """Manages real-time offer subscriptions via gossip and WebSocket.

    Subscribes to ``offers.{chain_id}`` gossip topics for each registered
    chain, processes events, updates the OfferCache, and forwards matching
    events to WebSocket subscribers via a notification callback.
    """

    def __init__(
        self,
        cache: OfferCache | None = None,
        on_event_callback: Any | None = None,
        gossip_client: GossipClient | None = None,
        lease_tracker: OfferLeaseTracker | None = None,
        offer_sync_factory: Any | None = None,
    ) -> None:
        # #3834: share the process-wide OfferCache — a fresh OfferCache()
        # per subscription leaked a redis client/pool/socket each time.
        self._cache = cache or get_offer_cache()
        self._on_event = on_event_callback
        self._subscription_tasks: dict[str, asyncio.Task[None]] = {}
        self._chain_status: dict[str, SubscriptionStatus] = {}
        self._chain_stats: dict[str, dict[str, Any]] = {}
        self._last_event_at: dict[tuple[str, str], datetime] = {}  # #1696 replay guard
        self._running = False
        self._gossip_subscriptions: dict[str, Any] = {}
        # B18: Gossip client (lazily created if not provided)
        self._gossip_client = gossip_client
        # B19: Lease tracker (lazily created if not provided)
        self._lease_tracker = lease_tracker
        # B20: Polling fallback — factory that returns an OfferSyncService-like
        # object with a ``sync_chain(chain_id)`` coroutine.  When None, polling
        # fallback is disabled (events still flow via gossip/in-memory).
        self._offer_sync_factory = offer_sync_factory
        # B20: Per-chain mode tracking and reconnect tasks
        self._reconnect_tasks: dict[str, asyncio.Task[None]] = {}
        self._last_event_time: dict[str, float] = {}

    @property
    def cache(self) -> OfferCache:
        return self._cache

    @property
    def running(self) -> bool:
        return self._running

    def set_gossip_client(self, client: GossipClient) -> None:
        """Set the gossip client (called by main.py on startup)."""
        self._gossip_client = client

    def set_lease_tracker(self, tracker: OfferLeaseTracker) -> None:
        """Set the lease tracker (called by main.py on startup)."""
        self._lease_tracker = tracker

    def set_offer_sync_factory(self, factory: Any) -> None:
        """Set the factory used to create OfferSyncService instances for polling fallback.

        ``factory`` must be a callable (sync or async) that returns an object
        with an ``async sync_chain(chain_id: str)`` method.
        """
        self._offer_sync_factory = factory

    def _get_gossip_client(self) -> GossipClient:
        if self._gossip_client is None:
            self._gossip_client = GossipClient(
                backend=settings.gossip_backend,
                redis_url=settings.gossip_broadcast_url,
            )
        return self._gossip_client

    def _get_lease_tracker(self) -> OfferLeaseTracker:
        if self._lease_tracker is None:
            self._lease_tracker = OfferLeaseTracker(redis_url=settings.lease_tracker_redis_url)
        return self._lease_tracker

    def get_chain_status(self) -> list[dict[str, Any]]:
        """Get subscription status for all chains."""
        results: list[dict[str, Any]] = []
        for chain_id, status in self._chain_status.items():
            stats = self._chain_stats.get(chain_id, {})
            results.append(
                {
                    "chain_id": chain_id,
                    "status": status.value,
                    "last_event": stats.get("last_event", ""),
                    "event_count": stats.get("event_count", 0),
                }
            )
        return results

    async def start_chain(self, chain_id: str) -> None:
        """Start subscribing to offer events for a single chain."""
        if chain_id in self._subscription_tasks:
            return
        self._running = True
        self._chain_status[chain_id] = SubscriptionStatus.SUBSCRIBED
        self._chain_stats[chain_id] = {"last_event": "", "event_count": 0}
        self._last_event_time[chain_id] = time.monotonic()
        task = create_task_with_logging(self._subscribe_loop(chain_id), name=f"offer-sub-{chain_id}")
        self._subscription_tasks[chain_id] = task
        logger.info("Started offer subscription for chain %s", chain_id)

    async def stop_chain(self, chain_id: str) -> None:
        """Stop subscribing to a chain."""
        # Cancel reconnect task if running
        reconnect = self._reconnect_tasks.pop(chain_id, None)
        if reconnect:
            reconnect.cancel()
            try:
                await reconnect
            except asyncio.CancelledError:
                pass
        task = self._subscription_tasks.pop(chain_id, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # Close gossip subscription
        sub = self._gossip_subscriptions.pop(chain_id, None)
        if sub is not None:
            try:
                sub.close()  # ratchet: unawaited-async
            except _ops_error_types():
                logger.debug("Gossip subscription close failed for chain %s", chain_id, exc_info=True)
        self._chain_status[chain_id] = SubscriptionStatus.DISCONNECTED
        logger.info("Stopped offer subscription for chain %s", chain_id)

    async def stop_all(self) -> None:
        """Stop all subscription tasks."""
        self._running = False
        for chain_id in list(self._subscription_tasks):
            await self.stop_chain(chain_id)

    def is_chain_subscribed(self, chain_id: str) -> bool:
        """True while a subscription/reconnect task pair exists for chain_id."""
        return chain_id in self._subscription_tasks

    @property
    def subscribed_chain_count(self) -> int:
        """Number of chains with a live subscription task."""
        return len(self._subscription_tasks)

    # -- B19: Lease management ------------------------------------------------

    async def register_lease(self, node_id: str, chain_id: str, lease_token: str | None = None) -> float:
        """Create a subscriber lease in Redis (B19).

        TTL = heartbeat interval × 3.  Returns the expiry timestamp.

        ``lease_token`` (#3028) is the plaintext bearer token bound to the
        new lease; only its SHA-256 hash is stored. Callers must present the
        token on heartbeat/renew and WebSocket subscribe for a lease that
        already exists.
        """
        tracker = self._get_lease_tracker()
        duration = settings.offer_subscription_heartbeat_seconds * 3
        token_hash = hash_lease_token(lease_token) if lease_token else None
        return await tracker.register_subscriber(node_id=node_id, chain_id=chain_id, duration=duration, token_hash=token_hash)

    async def lease_token_state(self, node_id: str) -> tuple[bool, str | None]:
        """Return ``(active, token_hash)`` for a node's lease (#3028).

        ``token_hash`` is ``None`` for leases issued before token binding
        existed; routers treat those as unbound and refuse renewal until
        the lease expires and is re-issued.
        """
        tracker = self._get_lease_tracker()
        return await tracker.lease_token_state(node_id)

    async def renew_lease(self, node_id: str) -> float:
        """Renew a subscriber lease (B19).  Returns new expiry or 0.0."""
        tracker = self._get_lease_tracker()
        duration = settings.offer_subscription_heartbeat_seconds * 3
        return await tracker.extend_lease(node_id=node_id, duration=duration)

    async def validate_lease(self, node_id: str) -> bool:
        """Validate that a subscriber lease is still active (B19)."""
        tracker = self._get_lease_tracker()
        return await tracker.validate_lease(node_id=node_id)

    async def revoke_lease(self, node_id: str) -> bool:
        """Revoke a subscriber lease (B19)."""
        tracker = self._get_lease_tracker()
        return await tracker.revoke_lease(node_id=node_id)

    # -- B18/B20: Subscription loop -------------------------------------------

    async def _subscribe_loop(self, chain_id: str) -> None:
        """Subscribe to gossip topic and process events (B18 + B20).

        Uses the :class:`GossipClient` to subscribe to ``offers.{chain_id}``.
        If the subscription disconnects or is silent beyond the threshold,
        switches to polling fallback (B20).  A reconnect task periodically
        attempts to re-establish the gossip subscription.
        """
        topic = f"offers.{chain_id}"
        client = self._get_gossip_client()
        if not client.started:
            await client.start()

        subscription, queue = await self._open_gossip_subscription(chain_id, client, topic)

        silent_threshold = settings.subscription_silent_threshold_multiplier * settings.offer_subscription_heartbeat_seconds

        try:
            while self._running:
                # #3281: read the CURRENT subscription each iteration — a
                # successful reconnect swaps _gossip_subscriptions[chain_id]
                # for a fresh queue the captured `queue` would never see.
                await self._gossip_iteration(chain_id, self._current_queue(chain_id, queue), silent_threshold)
        except asyncio.CancelledError:
            pass
        except _ops_error_types() as e:
            logger.warning("Subscription loop error for chain %s: %s", chain_id, e)
            self._chain_status[chain_id] = SubscriptionStatus.RECONNECTING
        finally:
            self._gossip_subscriptions.pop(chain_id, None)
            if subscription is not None and hasattr(subscription, "close"):
                try:
                    subscription.close()  # ratchet: unawaited-async
                except _ops_error_types():
                    logger.debug("Gossip subscription close failed for chain %s", chain_id, exc_info=True)

    def _current_queue(self, chain_id: str, fallback: asyncio.Queue[Any]) -> asyncio.Queue[Any]:
        """Queue of the chain's current gossip subscription (#3281).

        ``_attempt_reconnect`` replaces ``_gossip_subscriptions[chain_id]``
        on success; resolving per iteration keeps the loop reading the live
        queue instead of the one captured at loop start. Entries may be a
        ``GossipSubscription`` (``.queue``), a bare ``asyncio.Queue``
        (in-memory fallback), or absent.
        """
        sub = self._gossip_subscriptions.get(chain_id)
        if sub is None:
            return fallback
        return sub.queue if hasattr(sub, "queue") else sub

    async def _open_gossip_subscription(self, chain_id: str, client: Any, topic: str) -> tuple[Any, asyncio.Queue[Any]]:
        """Subscribe to the gossip topic, falling back to a bare in-memory
        queue when the subscribe fails; also arms the B20 reconnect task.
        Returns ``(subscription_or_None, queue)``."""
        subscription: Any = None
        try:
            subscription = await client.subscribe(topic, max_queue_size=100)
            queue = subscription.queue
            self._gossip_subscriptions[chain_id] = subscription
            self._chain_status[chain_id] = SubscriptionStatus.SUBSCRIBED
            logger.info("Gossip subscription active for topic %s (chain %s)", topic, chain_id)
        except _ops_error_types() as e:
            logger.warning("Failed to subscribe to gossip topic %s: %s — using in-memory fallback", topic, e)
            # In-memory fallback: create a bare queue so publish_event still works
            queue = asyncio.Queue(maxsize=100)
            self._gossip_subscriptions[chain_id] = queue

        # B20: Start reconnect task (attempts to re-establish gossip every 60s)
        if settings.offer_subscription_fallback_to_polling:
            reconnect_task = create_task_with_logging(self._reconnect_loop(chain_id), name=f"offer-reconnect-{chain_id}")
            self._reconnect_tasks[chain_id] = reconnect_task
        return subscription, queue

    async def _gossip_iteration(self, chain_id: str, queue: asyncio.Queue[Any], silent_threshold: float) -> None:
        """One receive/decode/handle step of the subscription loop, including
        the B20 silence check on timeout."""
        try:
            raw = await asyncio.wait_for(queue.get(), timeout=settings.offer_subscription_heartbeat_seconds)
            # B18: Decode gossip message into OfferEvent
            event = self._decode_gossip_message(raw, chain_id)
            if event is not None and event.chain_id != chain_id:
                # #3061: the topic is the only trust boundary gossip has —
                # until publisher authentication exists, an event published
                # on offers.<A> must not mutate chain B's cache (a forged
                # DELETED would evict a legitimate offer).
                logger.warning(
                    "Dropped cross-chain offer event %s for %s on topic offers.%s",
                    event.event_type,
                    event.offer_id,
                    chain_id,
                )
                event = None
            if event is not None:
                self._last_event_time[chain_id] = time.monotonic()
                # B20: If we were in polling fallback, switch back to subscribed
                if self._chain_status[chain_id] == SubscriptionStatus.POLLING_FALLBACK:
                    self._chain_status[chain_id] = SubscriptionStatus.SUBSCRIBED
                    logger.info("Chain %s switched from polling_fallback to subscribed (gossip event received)", chain_id)
                await self._handle_event(event)
        except asyncio.TimeoutError:
            # B20: Check for silence → switch to polling fallback
            if self._chain_status[chain_id] == SubscriptionStatus.SUBSCRIBED:
                silent_for = time.monotonic() - self._last_event_time.get(chain_id, time.monotonic())
                if silent_for >= silent_threshold:
                    self._switch_to_polling(chain_id)

    def _decode_gossip_message(self, raw: Any, chain_id: str) -> OfferEvent | None:
        """Decode a raw gossip message into an :class:`OfferEvent`.

        The blockchain-node publishes ``OfferEvent`` dicts (via
        ``OfferEvent.to_dict()``).  This method tolerates dicts, raw
        ``OfferEvent`` instances, and unexpected payloads.
        """
        if isinstance(raw, OfferEvent):
            return raw
        if isinstance(raw, dict):
            try:
                return OfferEvent.from_dict(raw)
            except _ops_error_types():
                logger.debug("Failed to decode gossip dict as OfferEvent for chain %s", chain_id, exc_info=True)
                return None
        logger.debug("Unexpected gossip message type for chain %s: %s", chain_id, type(raw).__name__)
        return None

    # -- B20: Polling fallback ------------------------------------------------

    def _switch_to_polling(self, chain_id: str) -> None:
        """Switch a chain from subscription mode to polling fallback (B20)."""
        if self._chain_status[chain_id] == SubscriptionStatus.POLLING_FALLBACK:
            return
        if not settings.offer_subscription_fallback_to_polling:
            return
        self._chain_status[chain_id] = SubscriptionStatus.POLLING_FALLBACK
        logger.warning("Chain %s gossip subscription silent — switching to polling fallback", chain_id)

    async def _reconnect_loop(self, chain_id: str) -> None:
        """Periodically attempt to re-establish gossip subscription (B20).

        Runs every ``subscription_reconnect_interval_seconds`` (default 60s).
        On successful reconnection, switches back to subscription mode.
        Also performs a polling sync when in polling fallback mode.
        """
        try:
            while self._running:
                # AUDIT-RETRY (#1576): jitter the fixed reconnect interval so
                # a fleet of traders does not re-subscribe in lockstep.
                interval = settings.subscription_reconnect_interval_seconds
                await asyncio.sleep(interval * random.uniform(0.8, 1.2))
                if not self._running:
                    break  # type: ignore[unreachable]

                # B20: When in polling fallback, perform a poll sync
                if self._chain_status.get(chain_id) == SubscriptionStatus.POLLING_FALLBACK:
                    await self._poll_chain(chain_id)

                # B20: Attempt to re-establish gossip subscription
                await self._attempt_reconnect(chain_id)
        except asyncio.CancelledError:
            pass
        except _ops_error_types() as e:
            logger.warning("Reconnect loop error for chain %s: %s", chain_id, e)

    async def _poll_chain(self, chain_id: str) -> None:
        """Perform a single polling sync for a chain (B20 fallback)."""
        if self._offer_sync_factory is None:
            logger.debug("No offer_sync_factory configured — skipping poll for chain %s", chain_id)
            return
        try:
            factory = self._offer_sync_factory
            result = factory() if not asyncio.iscoroutinefunction(factory) else await factory()
            sync_svc = result
            await sync_svc.sync_chain(chain_id)
            logger.info("Polling fallback sync completed for chain %s", chain_id)
        except _ops_error_types() as e:
            logger.warning("Polling fallback sync failed for chain %s: %s", chain_id, e)

    async def _attempt_reconnect(self, chain_id: str) -> None:
        """Attempt to re-establish the gossip subscription for a chain (B20)."""
        topic = f"offers.{chain_id}"
        client = self._get_gossip_client()
        if not await self._ensure_gossip_backend(client):
            return

        # If we already have a LIVE Redis subscription, nothing to do. A dead
        # listener still looks connected (its queue never errors) — check the
        # listener task, not just the entry's shape (#3281).
        if client.using_redis and self._has_live_redis_subscription(chain_id):
            return

        try:
            new_sub = await client.subscribe(topic, max_queue_size=100)
            # Replace the old subscription/queue
            old = self._gossip_subscriptions.pop(chain_id, None)
            if old is not None and hasattr(old, "close"):
                try:
                    old.close()  # ratchet: unawaited-async
                except _ops_error_types():
                    logger.debug("Gossip subscription close failed for chain %s", chain_id, exc_info=True)
            self._gossip_subscriptions[chain_id] = new_sub
            self._last_event_time[chain_id] = time.monotonic()
            if self._chain_status[chain_id] == SubscriptionStatus.POLLING_FALLBACK:
                self._chain_status[chain_id] = SubscriptionStatus.SUBSCRIBED
                logger.info("Chain %s reconnected to gossip — switched back to subscription mode", chain_id)
            elif self._chain_status[chain_id] == SubscriptionStatus.RECONNECTING:
                self._chain_status[chain_id] = SubscriptionStatus.SUBSCRIBED
                logger.info("Chain %s gossip subscription re-established", chain_id)
        except _ops_error_types() as e:
            logger.debug("Reconnect attempt failed for chain %s: %s", chain_id, e)

    async def _ensure_gossip_backend(self, client: Any) -> bool:
        """Start the gossip client and retry a failed Redis backend (#3281).

        ``start()`` marks the client started even when Redis was down, so a
        recovered Redis would never be picked up without ``retry_backend``.
        Returns False when the client could not be started at all.
        """
        if not client.started:
            try:
                await client.start()
            except _ops_error_types():
                return False
        retry = getattr(client, "retry_backend", None)
        if retry is not None:
            try:
                await retry()
            except _ops_error_types():
                pass
        return True

    def _has_live_redis_subscription(self, chain_id: str) -> bool:
        """True when the chain's gossip entry is a live Redis listener (#3281).

        A dead ``_redis_listen`` task leaves a ``GossipSubscription`` that
        still hands out its queue — only the listener task tells the truth.
        Mem-backed subs (``listener_task=None``), bare in-memory fallback
        queues, and foreign subscription-like objects are all replaceable.
        """
        existing = self._gossip_subscriptions.get(chain_id)
        if isinstance(existing, GossipSubscription):
            task = existing.listener_task
            if task is not None and not task.done():
                return True
            logger.info("Chain %s gossip listener is dead — resubscribing", chain_id)
            return False
        if existing is not None and not isinstance(existing, asyncio.Queue) and hasattr(existing, "queue"):
            # Foreign subscription-like object: keep the old liveness
            # heuristic for non-GossipSubscription entries.
            return True
        return False

    _LAST_EVENT_MAX = 10000

    def _is_stale_event(self, event: OfferEvent) -> bool:
        """#1696: True when ``event`` is older than the last event applied for
        the same (chain, offer). Equal timestamps pass; events without a
        parseable timestamp are never dropped. Records the high-water mark."""
        try:
            ts = datetime.fromisoformat(event.timestamp)
        except (TypeError, ValueError):
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        key = (event.chain_id, event.offer_id)
        last = self._last_event_at.get(key)
        if last is not None and ts < last:
            return True
        if len(self._last_event_at) >= self._LAST_EVENT_MAX and key not in self._last_event_at:
            self._last_event_at.pop(next(iter(self._last_event_at)))
        self._last_event_at[key] = ts
        return False

    def _search_index(self) -> Any | None:
        """Resolve the process OfferSearchService singleton lazily (#2470)."""
        try:
            from ..state import get_search_service

            return get_search_service()
        # indexing must never break event handling
        except Exception:  # noqa: BLE001
            return None

    def _index_offer_for_search(self, offer: Any) -> None:
        index = self._search_index()
        if index is not None:
            try:
                index.index_offer(offer)
            # search indexing is best-effort
            except Exception:  # noqa: BLE001
                logger.debug("Search indexing skipped for offer %s", getattr(offer, "offer_id", "?"))

    def _unindex_offer_for_search(self, offer_id: str, chain_id: str) -> None:
        index = self._search_index()
        if index is not None:
            try:
                index.delete_offer(offer_id, chain_id)
            # search indexing is best-effort
            except Exception:  # noqa: BLE001
                logger.debug("Search unindex skipped for offer %s", offer_id)

    async def _handle_event(self, event: OfferEvent) -> None:
        """Process an offer event: update cache, notify subscribers."""
        if settings.offer_event_stale_guard_enabled and self._is_stale_event(event):
            logger.warning(
                "Dropped stale/replayed offer event %s for %s (chain %s)", event.event_type, event.offer_id, event.chain_id
            )
            return
        stats = self._chain_stats.setdefault(event.chain_id, {"last_event": "", "event_count": 0})
        stats["last_event"] = datetime.now(UTC).isoformat()
        stats["event_count"] = stats.get("event_count", 0) + 1

        if event.event_type == OfferEventType.DELETED.value:
            self._cache.delete_offer(event.offer_id, event.chain_id)
            self._unindex_offer_for_search(event.offer_id, event.chain_id)
            logger.debug("Deleted offer %s from cache (chain %s)", event.offer_id, event.chain_id)
        elif event.offer is not None:
            self._cache.set_offer(event.offer, ttl=settings.offer_cache_ttl_seconds)
            self._index_offer_for_search(event.offer)
            logger.debug("Updated offer %s in cache (chain %s, event=%s)", event.offer_id, event.chain_id, event.event_type)

        if self._on_event is not None:
            try:
                result = self._on_event(event)
                if asyncio.iscoroutine(result):
                    await result
            except _ops_error_types() as e:
                logger.warning("Event callback error: %s", e)

    def publish_event(self, event: OfferEvent) -> None:
        """Publish an offer event to the in-memory queue for a chain.

        This is used by tests and by the gossip integration layer to
        inject events into the subscription pipeline without a real
        gossip broker.
        """
        sub = self._gossip_subscriptions.get(event.chain_id)
        if sub is not None:
            queue = sub.queue if hasattr(sub, "queue") else sub
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("Offer event queue full for chain %s, dropping event", event.chain_id)
        else:
            # No active subscription — publish via gossip client in-memory backend
            client = self._get_gossip_client()
            try:
                # publish_local is async but we are sync here; schedule it
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    # create_task_with_logging keeps a strong ref and logs
                    # failures; bare ensure_future could be GC'd mid-flight
                    # (#3868).
                    create_task_with_logging(
                        client.publish_local(f"offers.{event.chain_id}", event),
                        name=f"publish_local-offers.{event.chain_id}",
                    )
                else:
                    loop.run_until_complete(client.publish_local(f"offers.{event.chain_id}", event))
            except _ops_error_types():
                logger.debug("publish_event fallback failed for chain %s", event.chain_id, exc_info=True)

    async def inject_event(self, event: OfferEvent) -> None:
        """Async inject an event directly into the handler (bypass queue).

        Used by tests and by the WebSocket endpoint to process events
        without going through the gossip subscription loop.
        """
        await self._handle_event(event)
