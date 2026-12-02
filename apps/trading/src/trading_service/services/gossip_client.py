"""Minimal gossip client for the trading service (v0.8.2 §B18).

Subscribes to Redis pub/sub topics (``offers.{chain_id}``) to receive
offer events published by the blockchain-node gossip broker.

The blockchain-node's ``GossipBroker`` / ``BroadcastGossipBackend``
(``apps/blockchain-node/src/aitbc_chain/gossip/broker.py``) lives in a
separate app package and imports blockchain-node-specific config/metrics,
so it cannot be imported directly here.  Instead, this module implements
a minimal Redis pub/sub subscriber that is wire-compatible with the
blockchain-node's message encoding (``GZ:``-prefixed base64 gzip, or
plain JSON — see ``aitbc_chain/network/compression.py``).

When Redis is unavailable the client gracefully degrades to an in-memory
``asyncio.Queue`` so the service keeps running (and tests pass without a
Redis instance).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import zlib
from collections import defaultdict
from contextlib import suppress
from typing import Any

from aitbc.async_tasks import create_task_with_logging
from aitbc.network import decompress_json

logger = logging.getLogger(__name__)

# redis is an optional dependency (lazy-imported inside the gossip/lease
# services); its error base joins the ops tuple lazily via
# _ops_error_types() (#3884) so importing redis.exceptions at module
# top does not pull the redis-py stack into every importer.

# Expected failure surface below: lazy redis import (ImportError), Redis
# transport errors, payload decode failures (binascii/JSON are ValueError;
# gzip/zlib raise OSError/EOFError/zlib.error), WebSocket-style send
# failures, and data-shape errors. RuntimeError covers abort-style raises;
# genuine BaseExceptions (incl. asyncio.CancelledError, handled explicitly
# where required) still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    EOFError,
    zlib.error,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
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


# Magic prefix that marks a compressed payload (mirrors blockchain-node).
COMPRESSION_PREFIX = "GZ:"


def _sanitize_url(url: str) -> str:
    """Remove credentials from a URL before logging (same convention as aitbc_chain)."""
    from urllib.parse import urlparse, urlunparse

    try:
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            netloc = f"{parsed.hostname or ''}"
            if parsed.port:
                netloc += f":{parsed.port}"
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except _ops_error_types():
        logger.debug("URL sanitize failed; using raw URL", exc_info=True)
    return url


def _decode_payload(data: Any) -> Any:
    """Decode a Redis pub/sub message into a Python object.

    Handles the ``GZ:``-prefixed base64 gzip format used by the
    blockchain-node gossip broker, as well as plain JSON and raw strings.
    """
    if isinstance(data, bytes | bytearray):
        data = data.decode("utf-8")
    if isinstance(data, str):
        if data.startswith(COMPRESSION_PREFIX):
            try:
                compressed = base64.b64decode(data[len(COMPRESSION_PREFIX) :])
                # Cap the inflate: a tiny compressed blob can expand without
                # bound (#1547). 4 MiB is ~4x the P2P gossip payload cap.
                return decompress_json(compressed, max_bytes=4 * 1024 * 1024)
            except _ops_error_types():
                # fall through to JSON parse
                logger.debug("Gossip payload decompress failed; trying plain JSON", exc_info=True)
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            return data
    return data


async def _close_gossip_subscription(pubsub: Any, sub_redis: Any, topic: str) -> None:
    """Close a gossip pub/sub subscription on every exit path (#1534).

    CancelledError is a BaseException: `except Exception` would not catch a
    second cancellation delivered inside these awaits, so suppress it
    explicitly — the original cancellation still propagates once this
    returns.
    """
    with suppress(asyncio.CancelledError, Exception):
        if pubsub is not None:
            await pubsub.unsubscribe(topic)
            await pubsub.aclose()
    with suppress(asyncio.CancelledError, Exception):
        if sub_redis is not None:
            await sub_redis.aclose()


class GossipSubscription:
    """A handle to a gossip topic subscription.

    Wraps an ``asyncio.Queue`` that receives decoded messages.  Call
    ``close()`` to unsubscribe and stop the background Redis listener.
    """

    def __init__(
        self,
        topic: str,
        queue: asyncio.Queue[Any],
        close_fn: Any,
        listener_task: asyncio.Task[None] | None = None,
    ) -> None:
        self.topic = topic
        self._queue = queue
        self._close_fn = close_fn
        # #3281: the Redis listener task (None for in-memory subs). A dead
        # listener still hands out a live-looking queue — callers must check
        # this before treating the subscription as connected.
        self._listener_task = listener_task

    @property
    def queue(self) -> asyncio.Queue[Any]:
        return self._queue

    @property
    def listener_task(self) -> asyncio.Task[None] | None:
        """Background Redis listener task; ``None`` for in-memory subs."""
        return self._listener_task

    @property
    def alive(self) -> bool:
        """False once the Redis listener task has ended (#3281)."""
        return self._listener_task is None or not self._listener_task.done()

    async def get(self, timeout: float | None = None) -> Any:
        """Get the next message, optionally with a timeout."""
        if timeout is not None:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        return await self._queue.get()

    def close(self) -> None:
        """Unsubscribe and release resources."""
        try:
            self._close_fn()
        except _ops_error_types():
            logger.debug("Error closing gossip subscription for %s", self.topic, exc_info=True)


class GossipClient:
    """Minimal Redis pub/sub gossip client for the trading service.

    On startup, attempts to connect to Redis.  If the connection fails,
    falls back to an in-memory backend so the service remains functional
    (events can be injected via ``publish_local``).
    """

    def __init__(self, backend: str = "broadcast", redis_url: str = "redis://localhost:6379") -> None:
        self._backend = backend.lower()
        self._redis_url = redis_url
        self._redis: Any = None
        self._started = False
        # #1618: start() has an await point between assigning self._redis and
        # finishing, so racing subscribe() calls each opened their own
        # connection while only the last assignment stayed tracked. The lock
        # makes the connect block run exactly once; losers wait and re-check.
        self._start_lock = asyncio.Lock()
        # In-memory fallback topics (used when Redis is unavailable)
        self._mem_topics: dict[str, list[asyncio.Queue[Any]]] = defaultdict(list)
        self._mem_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def using_redis(self) -> bool:
        """True if the Redis backend is active (not in-memory fallback)."""
        return self._redis is not None

    async def start(self) -> None:
        """Start the gossip client — connect to Redis if configured."""
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            if self._backend in {"broadcast", "redis"}:
                try:
                    import redis.asyncio as aioredis

                    self._redis = aioredis.Redis.from_url(self._redis_url, socket_timeout=5, socket_connect_timeout=5)
                    await asyncio.to_thread(lambda: None)  # yield
                    pong = await self._redis.ping()
                    logger.info("GossipClient connected to Redis (%s): ping=%s", _sanitize_url(self._redis_url), pong)
                except _ops_error_types() as e:
                    logger.warning(
                        "GossipClient Redis connection failed (%s), using in-memory fallback: %s",
                        _sanitize_url(self._redis_url),
                        e,
                    )
                    self._redis = None
            self._started = True

    async def retry_backend(self) -> None:
        """Re-attempt the Redis connection after a failed start (#3281).

        ``start()`` marks the client started even when Redis was down, so
        without this the in-memory fallback would be permanent for the
        process lifetime. Safe to call repeatedly — a no-op while Redis is
        connected or the backend isn't Redis.
        """
        if self._redis is not None or self._backend not in {"broadcast", "redis"}:
            return
        async with self._start_lock:
            if self._redis is not None:
                return
            try:
                import redis.asyncio as aioredis

                candidate = aioredis.Redis.from_url(self._redis_url, socket_timeout=5, socket_connect_timeout=5)
                pong = await candidate.ping()
                self._redis = candidate
                logger.info("GossipClient Redis reconnected (%s): ping=%s", _sanitize_url(self._redis_url), pong)
            except _ops_error_types() as e:
                logger.debug("GossipClient Redis retry failed (%s): %s", _sanitize_url(self._redis_url), e)

    async def stop(self) -> None:
        """Stop the gossip client and release resources."""
        self._started = False
        for task in list(self._tasks):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, *_ops_error_types()):
                logger.debug("Gossip task did not stop cleanly during shutdown", exc_info=True)
        self._tasks.clear()
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except _ops_error_types():
                logger.debug("Redis close failed during gossip shutdown", exc_info=True)
            self._redis = None
        async with self._mem_lock:
            self._mem_topics.clear()
        logger.info("GossipClient stopped")

    async def subscribe(self, topic: str, max_queue_size: int = 100) -> GossipSubscription:
        """Subscribe to a gossip topic.

        Returns a ``GossipSubscription`` whose queue receives decoded
        messages.  When Redis is active, a background task listens to the
        Redis pub/sub channel and pushes decoded messages.  When in
        fallback mode, messages arrive via ``publish_local``.
        """
        if not self._started:
            await self.start()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)

        if self._redis is not None:
            stop_event = asyncio.Event()
            task = create_task_with_logging(self._redis_listen(topic, queue, stop_event), name=f"gossip-sub-{topic}")
            self._tasks.add(task)
            # Drop done listeners immediately — otherwise every closed
            # subscription leaves its task (and payload frames) pinned until
            # stop() (#3868).
            task.add_done_callback(self._tasks.discard)

            def _close() -> None:
                stop_event.set()
                task.cancel()

            return GossipSubscription(topic=topic, queue=queue, close_fn=_close, listener_task=task)

        # In-memory fallback
        async with self._mem_lock:
            self._mem_topics[topic].append(queue)

        def _close_mem() -> None:
            create_task_with_logging(self._mem_remove(topic, queue), name=f"gossip-unsubscribe-{topic}")

        return GossipSubscription(topic=topic, queue=queue, close_fn=_close_mem)

    async def _redis_listen(self, topic: str, queue: asyncio.Queue[Any], stop_event: asyncio.Event) -> None:
        """Listen on the Redis pub/sub channel for ``topic`` and push decoded
        messages onto ``queue`` until cancelled or ``stop_event`` is set."""
        # #1534: pubsub/sub_redis must be closed on EVERY exit path —
        # the old code only cleaned up after the listen() loop ended
        # normally, so task.cancel() (GossipSubscription.close) leaked
        # the dedicated connection and its server-side SUBSCRIBE.
        sub_redis: Any = None
        pubsub: Any = None
        try:
            import redis.asyncio as aioredis

            sub_redis = aioredis.Redis.from_url(self._redis_url, socket_timeout=None, socket_connect_timeout=5)
            pubsub = sub_redis.pubsub()
            await pubsub.subscribe(topic)
            logger.info("GossipClient subscribed to Redis topic: %s", topic)
            async for message in pubsub.listen():
                if stop_event.is_set():
                    break
                if message["type"] != "message":
                    continue
                try:
                    decoded = _decode_payload(message["data"])
                    # Handle batched messages (list) or single (dict)
                    if isinstance(decoded, list):
                        for item in decoded:
                            await queue.put(item)
                    else:
                        await queue.put(decoded)
                except _ops_error_types():
                    logger.debug("Error decoding gossip message for %s", topic, exc_info=True)
        except asyncio.CancelledError:
            pass
        except _ops_error_types() as e:
            logger.warning("GossipClient Redis subscription error for %s: %s", topic, e)
        finally:
            await _close_gossip_subscription(pubsub, sub_redis, topic)

    async def _mem_remove(self, topic: str, queue: asyncio.Queue[Any]) -> None:
        """Detach ``queue`` from the in-memory topic subscriber list."""
        async with self._mem_lock:
            queues = self._mem_topics.get(topic)
            if queues and queue in queues:
                queues.remove(queue)
                if not queues:
                    self._mem_topics.pop(topic, None)

    async def publish_local(self, topic: str, message: Any) -> None:
        """Publish a message to in-memory subscribers (fallback mode only).

        This is used by tests and by ``publish_event`` to inject events
        without a real Redis backend.
        """
        async with self._mem_lock:
            queues = list(self._mem_topics.get(topic, []))
        for q in queues:
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                logger.warning("Gossip in-memory queue full for topic %s, dropping", topic)
