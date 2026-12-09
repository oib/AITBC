from __future__ import annotations

import asyncio
import os
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from aitbc.async_tasks import create_task_with_logging

from ...metrics import metrics_registry
from .._internal import (
    _cached_message_id,
    _increment_publication,
    _message_id,
    _set_queue_gauge,
    bounded_topic_label,
)

from ..telemetry import gossip_event, gossip_mesh_cap_terminal_total, gossip_mesh_message_forward_total


def _message_forward_level() -> str:
    """Journal level for per-message forward events (#4516). INFO was chosen
    for req-5 cross-node reconstruction, but reconstruction is episodic
    debugging while the volume is permanent — 1034 lines/2h on hub, the
    fleet's largest single noise source. Default DEBUG; flip to ``info``
    via AITBC_GOSSIP_FORWARD_LEVEL for a reconstruction session. Volume/
    attribution statistics are level-independent — the prometheus counter
    above emits regardless."""
    return os.getenv("AITBC_GOSSIP_FORWARD_LEVEL", "debug")


from .base import GossipBackend, TopicSubscription


class MeshGossipBackend(GossipBackend):
    """Fan-out / merge gossip over a local bus plus direct links to every peer.

    Every validator runs this backend in its node process with:

    * ``local`` – the intra-host bus (normally Redis) shared with the node's own
      RPC process, whose ``/rpc/gossip/ws`` handler bridges inbound peer
      connections into that bus.
    * ``peers`` – one ``WebsocketGossipBackend`` per remote validator, pointing
      at that validator's ``/rpc/gossip/ws``.

    ``publish`` writes to the local bus synchronously and pushes to every peer
    best-effort in the background, so a slow or dead peer never blocks the
    caller (PBFT awaits its broadcasts). ``subscribe`` merges the local bus and
    all peer links into one queue and drops duplicates by message id, because
    the same message legitimately arrives over several links (direct push from
    the origin plus relay through each peer's RPC bridge). Peers that cannot be
    reached at subscribe time are retried in the background with backoff.

    The topology has no central relay: as long as a validator's node process
    can reach a quorum of peer RPC endpoints, consensus messages flow even when
    any single node (including the hub) is down.
    """

    def __init__(
        self,
        local: GossipBackend,
        peers: dict[str, GossipBackend],
        *,
        dedup_ttl: float = 300.0,
        dedup_max_size: int = 10000,
        peer_publish_timeout: float = 30.0,
        max_inflight_per_peer: int = 64,
        retry_min_delay: float = 1.0,
        retry_max_delay: float = 30.0,
        per_subscription_dedup: bool = False,
    ) -> None:
        self._local = local
        # #1701: the shared dedup table lets one subscription claim a message
        # first so every other subscription on the same topic never sees it.
        # When True each subscription dedups independently (still collapsing
        # the same message arriving over several links into one delivery).
        self._per_subscription_dedup = per_subscription_dedup
        self._peers = dict(peers)
        self._dedup_ttl = dedup_ttl
        self._dedup_max_size = dedup_max_size
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._seen_lock = asyncio.Lock()
        self._peer_publish_timeout = peer_publish_timeout
        self._max_inflight_per_peer = max_inflight_per_peer
        self._inflight: dict[str, set[asyncio.Task[None]]] = defaultdict(set)
        self._retry_min_delay = retry_min_delay
        self._retry_max_delay = retry_max_delay
        self._subscriptions: set[_MeshSubscription] = set()
        self._running = False

    @property
    def peer_names(self) -> list[str]:
        return list(self._peers.keys())

    async def start(self) -> None:
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        # #1308: event-loop lag sampler (idempotent per loop; peer backends
        # also call it — covers the no-peer / local-bus-only case).
        from ..telemetry import ensure_event_loop_lag_monitor

        ensure_event_loop_lag_monitor()
        await self._local.start()
        for name, peer in self._peers.items():
            try:
                await peer.start()
            # pluggable gossip backend start surface is untyped
            except Exception as e:  # noqa: BLE001
                logger.warning("Mesh gossip peer %s failed to start: %s", name, e)
        self._running = True
        metrics_registry.set_gauge("gossip_mesh_peers_configured", float(len(self._peers)))

    async def _remember(self, message_id: str) -> bool:
        """Record ``message_id``; return True if it was already seen recently."""
        now = time.monotonic()
        async with self._seen_lock:
            seen = self._seen
            while seen:
                oldest_id, oldest_ts = next(iter(seen.items()))
                if now - oldest_ts <= self._dedup_ttl:
                    break
                seen.pop(oldest_id, None)
            if message_id in seen:
                return True
            seen[message_id] = now
            if len(seen) > self._dedup_max_size:
                seen.popitem(last=False)
            return False

    def _spawn_peer_publish(
        self,
        name: str,
        coro_factory: Callable[[], Any],
        topic: str,
        message: Any,
        *,
        batch_size: int | None = None,
    ) -> None:
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        inflight = self._inflight[name]
        # For publish_batch the id is a hash of the whole list — it does NOT
        # match the per-message ids the receiver's message_forward events use
        # (documented limitation; batch correlation is by topic+peer+time).
        # _cached_message_id: this runs once per peer spawn; the memoized id
        # is shared with the broker/backend publish path (#3874).
        event_id = _cached_message_id(topic, message)
        batch_field = {"batch_size": batch_size} if batch_size is not None else {}
        if len(inflight) >= self._max_inflight_per_peer:
            metrics_registry.increment("gossip_mesh_peer_publish_dropped_total")
            logger.warning(
                "Mesh gossip peer %s has %d publishes in flight; dropping message on %s",
                name,
                len(inflight),
                topic,
            )
            gossip_event(
                "peer_publish_dropped",
                peer=name,
                topic=topic,
                event_id=event_id,
                inflight=len(inflight),
                **batch_field,
                _level="warning",
            )
            return

        async def _run() -> None:
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(coro_factory(), timeout=self._peer_publish_timeout)
                _increment_publication("gossip_mesh_peer_publish", topic)
                gossip_event(
                    "peer_publish_done",
                    peer=name,
                    topic=topic,
                    event_id=event_id,
                    latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    **batch_field,
                )
            except asyncio.TimeoutError:
                # #1308 R6: cap-terminal is a distinct outcome from generic
                # failure — the attempt hit peer_publish_timeout, not an error.
                gossip_mesh_cap_terminal_total.labels(
                    peer=name, topic_class=bounded_topic_label(topic), outcome="cap_timeout"
                ).inc()
                gossip_event(
                    "peer_publish_cap_terminal",
                    peer=name,
                    topic=topic,
                    event_id=event_id,
                    attempt_age_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    bound_s=self._peer_publish_timeout,
                    outcome="cap_timeout",
                    **batch_field,
                    _level="info",
                )
            # pluggable gossip backend publish surface is untyped
            except Exception as e:  # noqa: BLE001
                _increment_publication("gossip_mesh_peer_publish_failed", topic)
                logger.info("Mesh gossip publish to peer %s on %s failed: %s", name, topic, e)
                gossip_event(
                    "peer_publish_failed",
                    peer=name,
                    topic=topic,
                    event_id=event_id,
                    latency_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    error=str(e)[:120],
                    **batch_field,
                    _level="info",
                )

        task = create_task_with_logging(_run(), name=f"mesh-gossip-publish:{name}:{topic}")
        inflight.add(task)
        task.add_done_callback(inflight.discard)

    @staticmethod
    def _publish_factory(peer: GossipBackend, topic: str, message: Any) -> Callable[[], Any]:
        # A plain zero-arg closure (as opposed to a `lambda p=peer: ...` default-arg
        # trick) so each call site's peer/topic/message are bound as genuine function
        # parameters -- correct per-iteration capture without confusing mypy's
        # inference of the lambda's implicit parameter type.
        return lambda: peer.publish(topic, message)

    @staticmethod
    def _publish_batch_factory(peer: GossipBackend, topic: str, messages: list[Any]) -> Callable[[], Any]:
        return lambda: peer.publish_batch(topic, messages)

    async def publish(self, topic: str, message: Any) -> None:
        if not self._running:
            raise RuntimeError("Mesh backend not started")
        await self._local.publish(topic, message)
        for name, peer in self._peers.items():
            self._spawn_peer_publish(name, self._publish_factory(peer, topic, message), topic, message)
        _increment_publication("gossip_mesh_publications", topic)

    async def publish_batch(self, topic: str, messages: list[Any]) -> None:
        if not self._running:
            raise RuntimeError("Mesh backend not started")
        if not messages:
            return
        await self._local.publish_batch(topic, messages)
        for name, peer in self._peers.items():
            self._spawn_peer_publish(
                name,
                self._publish_batch_factory(peer, topic, messages),
                topic,
                messages,
                batch_size=len(messages),
            )
        _increment_publication("gossip_mesh_publications", topic)

    async def subscribe(self, topic: str, max_queue_size: int = 100) -> TopicSubscription:
        if not self._running:
            raise RuntimeError("Mesh backend not started")
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
        sub = _MeshSubscription(self, topic, queue, max_queue_size)
        # The local bus is mandatory: without it the node cannot even hear its
        # own RPC bridge, so a failure here is a real error.
        await sub.attach("local", self._local, retry=False)
        for name, peer in self._peers.items():
            await sub.attach(name, peer, retry=True)
        from ...config import settings

        wait_peers = bool(getattr(settings, "gossip_mesh_subscribe_wait_peers_enabled", False))
        if wait_peers and _wait_peers_applies(topic, getattr(settings, "gossip_mesh_subscribe_wait_peers_topics", "")):
            timeout = float(getattr(settings, "gossip_mesh_subscribe_wait_peers_timeout_seconds", 2.0))
            await sub.wait_for_pending_peers(timeout)
        self._subscriptions.add(sub)

        def _unsubscribe() -> None:
            self._subscriptions.discard(sub)
            create_task_with_logging(sub.close(), name=f"mesh-gossip-unsub:{topic}")

        return TopicSubscription(topic=topic, queue=queue, _unsubscribe=_unsubscribe)

    async def shutdown(self) -> None:
        self._running = False
        for sub in list(self._subscriptions):
            with suppress(Exception):
                await asyncio.wait_for(sub.close(), timeout=5.0)
        self._subscriptions.clear()
        for tasks in self._inflight.values():
            for task in list(tasks):
                task.cancel()
        self._inflight.clear()
        for name, peer in self._peers.items():
            try:
                await asyncio.wait_for(peer.shutdown(), timeout=5.0)
            # pluggable gossip backend shutdown surface is untyped
            except Exception as e:  # noqa: BLE001
                from aitbc.aitbc_logging import get_logger

                get_logger(__name__).warning("Mesh gossip peer %s shutdown raised: %s", name, e)
        await self._local.shutdown()

    async def health(self) -> dict[str, Any]:
        """#1711: local bus must answer AND at least one configured peer link
        must be connected when peers are configured — with zero reachable
        peers the node cannot see attest/block gossip at all."""
        local = await self._local.health()
        peer_results = {name: await peer.health() for name, peer in self._peers.items()}

        def _peer_linked(result: dict[str, Any]) -> bool:
            # #1711 rework: ``ok`` alone is vacuous for a peer that never
            # completed a subscribe — the ws backend reports ok with an
            # empty topic list (``_ref_counts`` only fills after
            # ``_ensure_connection`` succeeds). A peer counts as connected
            # only when it is ok AND holds at least one subscribed topic
            # link, i.e. gossip can actually flow over it.
            return bool(result.get("ok")) and len(result.get("topics") or []) > 0

        connected = sum(1 for r in peer_results.values() if _peer_linked(r))
        configured = len(self._peers)
        ok = bool(local.get("ok")) and (configured == 0 or connected > 0)
        return {
            "ok": ok,
            "local_bus": local,
            "peers_connected": connected,
            "peers_configured": configured,
            "peer_detail": peer_results,
        }

    async def peer_status(self) -> dict[str, Any]:
        """#2417: flatten each configured peer link's own status for
        ``GET /rpc/gossip/peers``. The local bus is a transport, not a peer,
        so it is reported separately under ``local_bus``."""
        peers: list[dict[str, Any]] = []
        for name, peer in self._peers.items():
            try:
                status = await peer.peer_status()
            # a peer probe failure must not sink the whole report
            except Exception:  # noqa: BLE001
                status = {"peers": []}
            for entry in status.get("peers") or []:
                row = dict(entry)
                row.setdefault("name", name)
                peers.append(row)
        return {
            "peers": peers,
            "configured": len(self._peers),
            "running": self._running,
            "local_bus": await self._local.health(),
        }


def _wait_peers_applies(topic: str, prefixes: str) -> bool:
    """#2109: True when the #1764 peer wait covers ``topic``. An empty prefix
    list means every topic (the original behaviour)."""
    wanted = [p.strip() for p in str(prefixes or "").split(",") if p.strip()]
    return not wanted or any(topic.startswith(p) for p in wanted)


class _MeshSubscription:
    """One merged topic subscription across the local bus and all peer links."""

    def __init__(self, mesh: MeshGossipBackend, topic: str, queue: asyncio.Queue[Any], max_queue_size: int) -> None:
        self._mesh = mesh
        self._topic = topic
        self._queue = queue
        self._max_queue_size = max_queue_size
        self._sources: dict[str, TopicSubscription] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        self._pending_peers: set[str] = set()
        self._peers_ready = asyncio.Event()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def _peer_attached(self, name: str) -> None:
        self._pending_peers.discard(name)
        if not self._pending_peers:
            self._peers_ready.set()  # asyncio.Event.set() is synchronous

    async def wait_for_pending_peers(self, timeout: float) -> None:
        if not self._pending_peers:
            return
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        started = time.monotonic()
        try:
            await asyncio.wait_for(self._peers_ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            metrics_registry.increment("gossip_mesh_subscribe_peers_ready_timeout_total")
            logger.warning(
                "Mesh gossip %s: %d peer leg(s) still pending after %.1fs (%s)",
                self._topic,
                len(self._pending_peers),
                timeout,
                ", ".join(sorted(self._pending_peers)),
            )
        metrics_registry.observe("gossip_mesh_subscribe_peers_ready_seconds", time.monotonic() - started)

    async def _already_seen(self, event_id: str) -> bool:
        if not self._mesh._per_subscription_dedup:
            return await self._mesh._remember(event_id)
        # Single-threaded asyncio, no await between check and set: no lock needed.
        now = time.monotonic()
        seen = self._seen
        ttl = self._mesh._dedup_ttl
        while seen:
            oldest_id, oldest_ts = next(iter(seen.items()))
            if now - oldest_ts <= ttl:
                break
            seen.pop(oldest_id, None)
        if event_id in seen:
            return True
        seen[event_id] = now
        if len(seen) > self._mesh._dedup_max_size:
            seen.popitem(last=False)
        return False

    async def attach(self, name: str, backend: GossipBackend, *, retry: bool) -> None:
        try:
            source = await backend.subscribe(self._topic, max_queue_size=self._max_queue_size)
        except Exception as e:
            if not retry:
                raise
            from aitbc.aitbc_logging import get_logger

            get_logger(__name__).warning("Mesh gossip peer %s unavailable for %s; will retry: %s", name, self._topic, e)
            metrics_registry.increment("gossip_mesh_peer_subscribe_failed_total")
            self._pending_peers.add(name)
            # Local legs that attached earlier may have set _peers_ready while this set was still empty.
            self._peers_ready.clear()  # asyncio.Event.clear() is synchronous
            self._tasks[name] = create_task_with_logging(
                self._retry_attach(name, backend),
                name=f"mesh-gossip-retry:{name}:{self._topic}",
            )
            return
        self._sources[name] = source
        self._tasks[name] = create_task_with_logging(
            self._forward(name, source),
            name=f"mesh-gossip-forward:{name}:{self._topic}",
        )
        self._peer_attached(name)

    async def _retry_attach(self, name: str, backend: GossipBackend) -> None:
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        delay = self._mesh._retry_min_delay
        while not self._closed:
            await asyncio.sleep(delay)
            if self._closed:
                return  # type: ignore[unreachable]
            try:
                source = await backend.subscribe(self._topic, max_queue_size=self._max_queue_size)
            # pluggable gossip backend subscribe surface is untyped
            except Exception as e:  # noqa: BLE001
                delay = min(delay * 2, self._mesh._retry_max_delay)
                logger.info("Mesh gossip peer %s still unavailable for %s (retry in %ss): %s", name, self._topic, delay, e)
                gossip_event(
                    "subscribe_retry",
                    peer=name,
                    topic=self._topic,
                    next_delay_s=delay,
                    error=str(e)[:120],
                    _level="info",
                )
                continue
            logger.info("Mesh gossip peer %s attached for %s", name, self._topic)
            gossip_event("subscribe_attached", peer=name, topic=self._topic, _level="info")
            self._sources[name] = source
            # Replace ourselves with the forwarding loop for this source.
            self._tasks[name] = create_task_with_logging(
                self._forward(name, source),
                name=f"mesh-gossip-forward:{name}:{self._topic}",
            )
            self._peer_attached(name)
            return

    async def _forward(self, name: str, source: TopicSubscription) -> None:
        while not self._closed:
            message = await source.queue.get()
            event_id = _message_id(self._topic, message)
            if await self._already_seen(event_id):
                metrics_registry.increment("gossip_mesh_dedup_skipped_total")
                continue
            # #1308: receiver-side attribution — which link delivered this
            # message first, keyed by the same deterministic event id the
            # publisher used, so a single publish is reconstructable end to
            # end. INFO (not DEBUG): this is the receiver-side record req-5
            # reconstruction depends on at the default journal level; volume
            # is bounded by first-deliveries only (duplicates are skipped
            # above).
            gossip_mesh_message_forward_total.labels(source=name, topic_class=bounded_topic_label(self._topic)).inc()
            gossip_event(
                "message_forward",
                peer=name,
                topic=self._topic,
                event_id=event_id,
                _level=_message_forward_level(),
            )
            await self._queue.put(message)
            _set_queue_gauge(self._topic, self._queue.qsize())

    async def close(self) -> None:
        self._closed = True
        # asyncio.Event.set() is synchronous
        self._peers_ready.set()  # ratchet: unawaited-async
        # Snapshot once: tasks completing between the cancel loop and the
        # await loop mutate self._tasks ("dictionary changed size during
        # iteration" — #1739, exposed by real SIGTERM shutdown #1705).
        tasks = [t for t in self._tasks.values() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=2.0)
        self._tasks.clear()
        for source in self._sources.values():
            with suppress(Exception):
                # TopicSubscription.close() is synchronous
                source.close()  # ratchet: unawaited-async
        self._sources.clear()
