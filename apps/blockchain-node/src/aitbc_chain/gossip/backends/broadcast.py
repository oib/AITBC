from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from contextlib import asynccontextmanager, suppress
from typing import Any

from aitbc.async_tasks import create_task_with_logging

from ...metrics import metrics_registry
from .._internal import (
    _decode_batch,
    _encode_batch,
    _encode_message,
    _increment_publication,
    _set_queue_gauge,
)
from .base import GossipBackend, TopicSubscription

_redis_error_types_cache: tuple[type[BaseException], ...] | None = None


def _redis_error_types() -> tuple[type[BaseException], ...]:
    """``(redis.exceptions.RedisError,)`` when redis is importable, else ``()``.

    Resolved lazily inside except expressions (#3884): importing
    ``redis.exceptions`` at module top pulls the whole redis-py stack into
    every importer. A real ``RedisError`` can only be raised by a call that
    already imported redis, so resolving the type here keeps that cost off
    the import path.
    """
    global _redis_error_types_cache
    if _redis_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _redis_error_types_cache = ()
        else:
            _redis_error_types_cache = (RedisError,)
    return _redis_error_types_cache


async def _run_broadcast_subscription(
    url: str,
    topic: str,
    queue: asyncio.Queue[Any],
    stop_event: asyncio.Event,
    ready_event: asyncio.Event,
    stats: dict[str, Any],
) -> None:
    from aitbc.aitbc_logging import get_logger

    logger = get_logger(__name__)
    logger.info("[BROKER SUB] Starting redis subscription for topic: %s", topic)
    sub_redis: Any = None
    pubsub: Any = None
    try:
        import redis.asyncio as aioredis

        # Use a dedicated connection with a short read timeout for pubsub.
        # A blocking listen() cannot be interrupted by task.cancel() until a
        # message arrives, so we poll with get_message(timeout=0.5) instead.
        # This makes shutdown responsive and prevents 60-90s systemd stop hangs.
        sub_redis = aioredis.Redis.from_url(
            url,
            socket_timeout=None,
            socket_connect_timeout=5,
        )
        pubsub = sub_redis.pubsub()
        await pubsub.subscribe(topic)
        # asyncio.Event.set() is synchronous
        ready_event.set()  # ratchet: unawaited-async
        stats["ready"] = True
        logger.info("[BROKER SUB] Successfully subscribed to redis topic: %s", topic)
        while not stop_event.is_set():
            try:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
            except asyncio.CancelledError:
                logger.info("[BROKER SUB] Subscription cancelled for topic: %s", topic)
                break
            if stop_event.is_set():
                logger.info("[BROKER SUB] Stop event set for topic: %s", topic)
                break
            if message is None:
                continue
            if message["type"] != "message":
                continue
            # Per-message chatter duplicates gossip.telemetry metrics —
            # DEBUG keeps the default journal readable (#1574).
            logger.debug("[BROKER SUB] Received message from redis for topic %s", topic)
            stats["frames"] += 1
            try:
                for decoded in _decode_batch(message["data"]):
                    stats["items"] += 1
                    await queue.put(decoded)
                    _set_queue_gauge(topic, queue.qsize())
            except asyncio.CancelledError:
                logger.warning("[BROKER SUB] Decode/queue cancelled for topic: %s", topic)
                break
    except _redis_error_types() + (OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
        stats["last_error"] = f"{type(e).__name__}: {e}"
        logger.error("[BROKER SUB ERROR] Redis subscription error for topic %s: %s", topic, e)
    finally:
        await _finish_broadcast_subscription(pubsub, sub_redis, ready_event, stats)
    logger.info("[BROKER SUB] Redis subscription ended for topic: %s", topic)


async def _finish_broadcast_subscription(
    pubsub: Any,
    sub_redis: Any,
    ready_event: asyncio.Event,
    stats: dict[str, Any],
) -> None:
    """Mark the subscription ended and close its redis handles (best-effort)."""
    stats["ended"] = True
    # asyncio.Event.set() is synchronous
    ready_event.set()  # ratchet: unawaited-async
    with suppress(Exception):  # best-effort teardown; each handle guarded independently
        if pubsub is not None:
            await pubsub.aclose()
    with suppress(Exception):
        if sub_redis is not None:
            await sub_redis.aclose()


async def _await_subscription_ready(topic: str, ready_event: asyncio.Event, ready_timeout: float) -> None:
    """Wait for the redis SUBSCRIBE ack so a just-subscribed caller's publish
    cannot race ahead of it (#1306)."""
    from aitbc.aitbc_logging import get_logger

    logger = get_logger(__name__)
    started = time.monotonic()
    try:
        await asyncio.wait_for(ready_event.wait(), timeout=ready_timeout)
    except asyncio.TimeoutError:
        metrics_registry.increment("gossip_subscribe_ready_timeout_total")
        logger.warning("[BROKER SUB] subscription for %s not live after %.1fs", topic, ready_timeout)
    metrics_registry.observe("gossip_subscribe_ready_seconds", time.monotonic() - started)


async def _stop_broadcast_subscription(
    task: asyncio.Task[None],
    stop_event: asyncio.Event,
    lock: asyncio.Lock,
    tasks: set[asyncio.Task[None]],
) -> None:
    # StreamWriter.close/Event.set are synchronous
    stop_event.set()  # ratchet: unawaited-async
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    async with lock:
        tasks.discard(task)
        metrics_registry.set_gauge("gossip_broadcast_subscribers_total", float(len(tasks)))


class BroadcastGossipBackend(GossipBackend):
    """Redis pub/sub backend for cross-process gossip.

    Uses redis-py directly instead of the broadcaster library for
    compatibility with redis-py 8.x.

    Trust boundary (#1789 / #1538 residual): this bus is a *same-host*
    transport — fleet deployments bind redis to loopback and put the
    password in ``GOSSIP_BROADCAST_URL``. Remote, untrusted input enters
    through the relay/websocket path, which carries the validator
    challenge/response auth (``gossip_auth``) and restricted-topic rules.
    Messages on this bus are still re-verified downstream — blocks and
    attestations carry their own validator signatures — so a forged pub/sub
    frame can waste queue/CPU but cannot mint valid consensus state.

    What the bus MUST NOT become is a remote-unauthenticated channel:
    ``start()`` refuses a non-loopback redis URL that carries no password,
    so a misconfigured deployment fails closed instead of exposing raw
    pub/sub to the network.
    """

    _LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

    @classmethod
    def _check_url_auth(cls, url: str) -> None:
        """Reject non-loopback redis URLs without credentials (#1789).

        Loopback is allowed passwordless for dev/test; anything routable
        must authenticate — redis AUTH is the only access control this
        backend has, and every local service that can read the env file is
        already inside the host trust boundary.
        """
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.scheme not in ("redis", "rediss"):
            return  # non-redis schemes are rejected by from_url itself
        host = (parsed.hostname or "").lower()
        if host in cls._LOOPBACK_HOSTS:
            return
        if not parsed.password:
            raise ValueError(
                f"GOSSIP broadcast redis URL for non-loopback host {host!r} has no password; "
                "unauthenticated remote pub/sub would let any redis client forge gossip"
            )

    def __init__(self, url: str) -> None:
        self._url = url
        self._redis: Any = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()
        self._running = False

    async def start(self) -> None:
        if not self._running:
            import redis.asyncio as aioredis

            self._check_url_auth(self._url)
            self._redis = aioredis.Redis.from_url(self._url, socket_timeout=None, socket_connect_timeout=5)
            self._running = True

    async def publish(self, topic: str, message: Any) -> None:
        if not self._running:
            raise RuntimeError("Broadcast backend not started")
        payload = _encode_message(message)
        await self._redis.publish(topic, payload)
        _increment_publication("gossip_broadcast_publications", topic)

    async def publish_batch(self, topic: str, messages: list[Any]) -> None:
        """Publish a batch of messages as a single compressed Redis frame."""
        if not self._running:
            raise RuntimeError("Broadcast backend not started")
        if not messages:
            return
        payload = _encode_batch(messages)
        await self._redis.publish(topic, payload)
        _increment_publication("gossip_broadcast_publications", topic)

    async def subscribe(self, topic: str, max_queue_size: int = 100) -> TopicSubscription:
        from aitbc.aitbc_logging import get_logger

        from ...config import settings

        wait_ready = bool(getattr(settings, "gossip_subscribe_wait_ready_enabled", False))
        ready_timeout = float(getattr(settings, "gossip_subscribe_ready_timeout_seconds", 2.0))
        logger = get_logger(__name__)
        logger.info("BroadcastGossipBackend.subscribe called for topic: %s, running=%s", topic, self._running)
        if not self._running:
            raise RuntimeError("Broadcast backend not started")
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
        stop_event = asyncio.Event()
        # #1306: set once the redis SUBSCRIBE has been acknowledged (or the
        # attempt failed), so callers that publish a request right after
        # subscribing can wait for the subscription to be live.
        ready_event = asyncio.Event()
        # #1998 H4: observational counters surfaced on the TopicSubscription.
        stats: dict[str, Any] = {"frames": 0, "items": 0, "ready": False, "ended": False, "last_error": None}

        task = create_task_with_logging(
            _run_broadcast_subscription(self._url, topic, queue, stop_event, ready_event, stats),
            name=f"broadcast-sub:{topic}",
        )
        async with self._lock:
            self._tasks.add(task)
            metrics_registry.set_gauge("gossip_broadcast_subscribers_total", float(len(self._tasks)))

        if wait_ready:
            # Redis pub/sub does not buffer: a message published before the
            # SUBSCRIBE lands is lost. The task above only *schedules* the
            # subscription, so without this wait a request published right
            # after subscribe() can have its fast responses dropped (#1306).
            await _await_subscription_ready(topic, ready_event, ready_timeout)

        def _unsubscribe() -> None:
            create_task_with_logging(
                _stop_broadcast_subscription(task, stop_event, self._lock, self._tasks),
                name="broadcast_unsubscribe_stop",
            )

        return TopicSubscription(topic=topic, queue=queue, _unsubscribe=_unsubscribe, stats=stats)

    async def health(self) -> dict[str, Any]:
        """#1711: ping the local redis bus — the readiness heartbeat treats
        an unreachable bus as not-ready (attest/import starves)."""
        if not self._running or self._redis is None:
            return {"ok": False, "detail": "backend not running"}
        try:
            await asyncio.wait_for(self._redis.ping(), timeout=2.0)
        # health probe must not raise
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"redis ping failed: {exc}"}
        return {"ok": True}

    async def shutdown(self) -> None:
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        self._running = False
        async with self._lock:
            tasks = list(self._tasks)
            self._tasks.clear()
            metrics_registry.set_gauge("gossip_broadcast_subscribers_total", 0.0)
        for task in tasks:
            task.cancel()
            try:
                # The get_message(timeout=0.5) loop in _run_subscription should
                # respond to cancellation within one timeout, but cap the wait
                # so the RPC process can exit even if a Redis read is stuck.
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("Broadcast subscription task did not stop in time")
            except asyncio.CancelledError:
                pass
        if self._redis:
            try:
                await self._redis.aclose()
            except _redis_error_types() + (OSError, ValueError, TypeError, RuntimeError) as e:
                logger.warning("Failed to close broadcast redis connection: %s", e)


class _InProcessSubscriber:
    def __init__(self, queue: asyncio.Queue[Any]):
        self._queue = queue

    def __aiter__(self) -> Any:
        return self._iterator()

    async def _iterator(self) -> Any:
        while True:
            yield (await self._queue.get())


class _InProcessBroadcast:
    """Minimal in-memory broadcast substitute for tests when Starlette Broadcast is absent."""

    def __init__(self) -> None:
        self._topics: dict[str, list[asyncio.Queue[Any]]] = defaultdict(list)
        self._lock = asyncio.Lock()
        self._running = False

    async def connect(self) -> None:
        self._running = True

    async def disconnect(self) -> None:
        async with self._lock:
            self._topics.clear()
        self._running = False

    @asynccontextmanager
    async def subscribe(self, topic: str) -> Any:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        async with self._lock:
            self._topics[topic].append(queue)
        try:
            yield _InProcessSubscriber(queue)
        finally:
            async with self._lock:
                queues = self._topics.get(topic)
                if queues and queue in queues:
                    queues.remove(queue)

    async def publish(self, topic: str, message: Any) -> None:
        if not self._running:
            raise RuntimeError("Broadcast backend not started")
        async with self._lock:
            queues = list(self._topics.get(topic, []))
        for queue in queues:
            await queue.put(message)
