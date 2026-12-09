from __future__ import annotations

import asyncio
import json
import os
import random
import ssl
import time
import uuid
from contextlib import suppress
from typing import Any

import websockets
import websockets.exceptions

from aitbc.async_tasks import create_task_with_logging
from aitbc.crypto.consensus_signing import sign_consensus_message
from aitbc.crypto.signature_recovery import canonical_address

from ...config import settings
from .._internal import (
    _cached_message_id,
    _cached_wire_payload,
    _message_id,
    _peer_name,
    bounded_topic_label,
)
from ..gossip_auth import build_auth_message, channel_scope
from ..telemetry import (
    close_code_class,
    ensure_event_loop_lag_monitor,
    gossip_event,
    gossip_peer_ack_late_total,
    gossip_peer_connection_events_total,
    gossip_peer_publish_ack_seconds,
    gossip_peer_publish_attempts_total,
    gossip_peer_publish_retry_delay_seconds,
    gossip_peer_publish_terminal_total,
    gossip_peer_reconnect_attempts_total,
    gossip_peer_reconnect_delay_seconds,
)
from .base import GossipBackend, TopicSubscription

# #1801: bounded set of connect-failure classes for the code_class metric
# label and connect_failed event field — enough to tell an instant EINVAL
# storm from timeouts/refusals without exploding label cardinality.
_CONNECT_ERRNO_NAMES = {
    "EINVAL",
    "ECONNREFUSED",
    "ETIMEDOUT",
    "ECONNRESET",
    "ECONNABORTED",
    "EHOSTUNREACH",
    "ENETUNREACH",
    "EADDRNOTAVAIL",
    "EAGAIN",
    "EMFILE",
    "ENFILE",
    "ENOBUFS",
    "EACCES",
    "EPERM",
}


# Server->client control frames that are handshake/keepalive bookkeeping, never
# gossip payloads — the reader must not deliver them into subscriber queues
# (#1874). ``ping`` is the server's idle-timeout keepalive; delivered, every
# PBFT topic subscriber counted it as a malformed vote (~130 ``drop
# reason=malformed`` per node per 10 min, drill2 R7), inflating
# ``pbft_intake_drop_*``.
_CONTROL_FRAME_TYPES = frozenset({"peer_auth_ok", "peer_auth_error", "ping"})


def _connect_error_class(exc: BaseException) -> str:
    """Map a connect() failure to a bounded class label (#1801)."""
    import errno as _errno

    err = getattr(exc, "errno", None)
    if err is None:
        return "none"
    name = _errno.errorcode.get(err, "")
    return name if name in _CONNECT_ERRNO_NAMES else "other"


class WebsocketGossipBackend(GossipBackend):
    """Cross-node gossip over a WebSocket (wss) connection.

    Each topic is multiplexed over its own WebSocket to the endpoint
    ``<base_url>?topic=<topic>&client_id=<id>``. Messages are JSON-encoded.
    Outgoing messages are tracked for a short time so that the broker-level
    echo caused by the server re-broadcasting is ignored.

    v0.7.6+: publish() waits for the server echo (ack) before returning.
    This detects silent ``CLOSE-WAIT`` sockets where the OS accepts the send()
    but the peer is no longer reading, because the echo never comes back.

    #2731: the dial URL carries ``puback=1`` so a peer that understands it
    answers each publish with an explicit ``puback`` frame — broker acceptance
    (dedup/enqueue success, not durability or downstream delivery). The echo
    remains the fallback ack for peers that do not send one.
    """

    def __init__(
        self,
        base_url: str,
        *,
        chain_id: str | None = None,
        suppress_echo_ttl: float = 5.0,
        ack_timeout: float = 10.0,
        peer_name: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # #1308: peer attribution for telemetry — mesh passes the configured
        # peer name; a bare websocket backend derives host[:port] from the URL.
        self._peer_name = peer_name or _peer_name(self._base_url)
        self._client_id = uuid.uuid4().hex
        # Chain demux (#1159): an explicit chain_id wins; otherwise a
        # ``?chain=<id>`` already present in base_url is preserved. Neither
        # means a legacy single-chain dial with no chain param.
        from urllib.parse import parse_qs, urlsplit

        base_parts = urlsplit(self._base_url)
        self._base_parts = base_parts
        query_chain = parse_qs(base_parts.query).get("chain", [None])[0]
        self._chain_id = chain_id or (query_chain.strip() if query_chain else None)
        self._ssl_context: ssl.SSLContext | None = None
        if self._base_url.startswith("wss://"):
            self._ssl_context = ssl.create_default_context()
        self._websockets: dict[str, Any] = {}
        # #1704: one queue PER SUBSCRIBER per topic — the reader fans out.
        # Sharing a single queue made concurrent subscribers competing
        # consumers: each inbound message was delivered to exactly one of
        # them, silently splitting the stream.
        self._queues: dict[str, list[asyncio.Queue[Any]]] = {}
        self._readers: dict[str, asyncio.Task[None]] = {}
        self._ref_counts: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._running = False
        self._echo_ttl = suppress_echo_ttl
        # Per-worker echo dedupe (Refs #745): the same message CAN be
        # delivered once per worker — downstream tx-hash dedupe in the
        # mempool is the authority, so this map only trims the common
        # same-worker echo case.
        self._sent_message_ids: dict[str, float] = {}
        self._sent_lock = asyncio.Lock()
        self._reconnecting: set[str] = set()
        self._reconnect_backoff: dict[str, float] = {}
        # #4500: monotonic timestamp before which no fresh dial may be
        # attempted for the topic, shared by the subscriber-reconnect loop
        # AND the publish path. Set (with jitter) whenever a dial fails;
        # cleared on connect success. Before this, publishes redialed at
        # full consensus-round cadence with zero backoff — a mass-outage
        # never healed because the reconnect storm was self-sustaining.
        self._connect_cooloff_until: dict[str, float] = {}
        self._ack_timeout = ack_timeout
        # #1308: msg_id -> (ack event, attempt number) for the in-flight wait.
        self._ack_events: dict[str, tuple[asyncio.Event, int]] = {}
        self._ack_lock = asyncio.Lock()
        # #2731: msg_id -> broker-side rejection delivered by a ``puback``
        # frame. The waiting publisher raises it as the attempt's error
        # outcome — the same single-retry path as a transport failure.
        self._ack_errors: dict[str, RuntimeError] = {}
        # #1308: msg_id -> (attempt that timed out, monotonic ts). Attempt
        # correlation is required because echoes carry no attempt nonce: an
        # echo that satisfies a *later* attempt's wait is that attempt's own
        # ack, not a late ack for the earlier one.
        self._ack_timeouts: dict[str, tuple[int, float]] = {}
        # #1308: msg_id -> attempt number of a timeout superseded by a later
        # attempt's ack (read once by the publish telemetry, then popped).
        self._ack_prior_timeout: dict[str, int] = {}
        self._connect_locks: dict[str, asyncio.Lock] = {}
        # #1874: peer credential for public-topic publish. Defaults to this
        # node's BLOCKCHAIN_RPC_API_KEY — on self-serve joins that env var IS
        # the issued join key, so one source covers fleet and open-island
        # peers. Sent in-band as a peer_auth frame, never in the URL (access
        # logs record query strings).
        self._api_key = api_key if api_key is not None else (os.getenv("BLOCKCHAIN_RPC_API_KEY") or None)

    async def start(self) -> None:
        self._running = True
        # #1308: event-loop lag sampler — the starvation signal behind the
        # synchronized 1011 bursts. Idempotent per running loop.
        ensure_event_loop_lag_monitor()

    def _connect_lock(self, topic: str) -> asyncio.Lock:
        """Return a per-topic lock used to serialize connection work."""
        if topic not in self._connect_locks:
            self._connect_locks[topic] = asyncio.Lock()
        return self._connect_locks[topic]

    def _is_websocket_open(self, ws: Any) -> bool:
        """Return True if a websockets connection is open.

        websockets >=14 replaced the ``open`` property with a ``state``
        attribute.  Check both so we work on the version in the venv.
        """
        if getattr(ws, "open", False):
            return True
        state = getattr(ws, "state", None)
        if state is None:
            return False
        # state may be an enum or an integer (State.OPEN == 1)
        return getattr(state, "name", None) == "OPEN" or state == 1

    def _compute_message_id(self, topic: str, message: Any) -> str:
        """Compute a stable message identifier for echo suppression and ack matching."""
        return _message_id(topic, message)

    async def _record_sent(self, msg_id: str) -> None:
        """Record an already-computed message id for echo suppression.

        The id is derived once per publish in ``_publish_with_ack``
        (``_cached_message_id``) and threaded through here — recomputing it
        would re-digest multi-hundred-KB payloads a second time (#3874).
        """
        now = time.monotonic()
        async with self._sent_lock:
            self._sent_message_ids[msg_id] = now
            for k, ts in list(self._sent_message_ids.items()):
                if now - ts > self._echo_ttl:
                    del self._sent_message_ids[k]

    async def _ack_wait_snapshot(self, msg_id: str) -> tuple[tuple[asyncio.Event, int] | None, int | None]:
        """(in-flight ack entry, timed-out attempt) for msg_id, pruning stale
        timeout markers. Single lock acquisition keeps the pair consistent."""
        async with self._ack_lock:
            entry = self._ack_events.get(msg_id)
            timed = self._ack_timeouts.get(msg_id)
            now = time.monotonic()
            for k, (_, ts) in list(self._ack_timeouts.items()):
                if now - ts > self._echo_ttl:
                    del self._ack_timeouts[k]
            return entry, timed[0] if timed is not None else None

    async def _supersede_timed_out(self, msg_id: str, timed_out_attempt: int) -> None:
        """A later attempt's ack arrived: the earlier attempt's timeout marker
        is superseded (its echo is unobservable — the socket was torn down at
        retry) and recorded once for the publish_ack event."""
        async with self._ack_lock:
            if msg_id in self._ack_timeouts:
                del self._ack_timeouts[msg_id]
                self._ack_prior_timeout[msg_id] = timed_out_attempt

    async def _suppressed_sent(self, msg_id: str) -> bool:
        """Refresh-and-prune the sent-id echo-suppression set; True when this
        id was sent recently enough that the echo must be swallowed."""
        now = time.monotonic()
        suppressed = False
        async with self._sent_lock:
            if msg_id in self._sent_message_ids:
                self._sent_message_ids[msg_id] = now
                suppressed = True
            for k, ts in list(self._sent_message_ids.items()):
                if now - ts > self._echo_ttl:
                    del self._sent_message_ids[k]
        return suppressed

    async def _record_late_ack(self, msg_id: str, topic: str, timed_out_attempt: int) -> None:
        """Count a true late ack: an echo suppressed as already-sent for a
        msg_id whose LAST attempt timed out — the only late-ack case that is
        observable (echoes carry no attempt nonce)."""
        async with self._ack_lock:
            timed = self._ack_timeouts.get(msg_id)
            if timed is None or timed[0] != timed_out_attempt:
                return
            del self._ack_timeouts[msg_id]
        gossip_peer_ack_late_total.labels(
            peer=self._peer_name,
            topic_class=bounded_topic_label(topic),
            attempt=str(timed_out_attempt),
        ).inc()
        gossip_event(
            "ack_late",
            peer=self._peer_name,
            topic=topic,
            event_id=msg_id,
            attempt=timed_out_attempt,
            _level="info",
        )

    async def _is_echo(self, topic: str, message: Any) -> bool:
        msg_id = self._compute_message_id(topic, message)
        # If we are waiting for an ack, the echo sets the event and is suppressed.
        ack_entry, timed_out_attempt = await self._ack_wait_snapshot(msg_id)
        if ack_entry is not None:
            ack_event, waiting_attempt = ack_entry
            if timed_out_attempt is not None and timed_out_attempt < waiting_attempt:
                # This echo satisfies the CURRENT attempt's wait — it is that
                # attempt's own ack, not a late ack for the timed-out one.
                await self._supersede_timed_out(msg_id, timed_out_attempt)
            # asyncio.Event.set() is synchronous
            ack_event.set()  # ratchet: unawaited-async
            return True
        suppressed = await self._suppressed_sent(msg_id)
        if suppressed and timed_out_attempt is not None:
            await self._record_late_ack(msg_id, topic, timed_out_attempt)
        return suppressed

    async def _handle_puback(self, topic: str, message: dict[str, Any]) -> None:
        """Resolve one in-flight publish wait from an explicit ``puback`` (#2731).

        Only peers the dialer flagged with ``?puback=1`` send these frames.
        ``ok`` reports whether the peer's ``GossipBroker.publish`` returned
        without raising — a dedup skip or priority-queue enqueue counts as
        accepted, so it is NOT a durability or downstream-delivery guarantee.
        Malformed frames, unknown event ids and acks for other topics are
        dropped here and never reach subscriber queues.
        """
        event_id = message.get("event_id")
        ok = message.get("ok")
        if not isinstance(event_id, str) or not event_id.startswith(f"{topic}:") or type(ok) is not bool:
            return
        # Same snapshot the echo path takes (_is_echo): entry plus any
        # timed-out attempt marker, with the usual TTL pruning.
        ack_entry, timed_out_attempt = await self._ack_wait_snapshot(event_id)
        if ack_entry is None or ack_entry[0].is_set():
            return
        ack_event, waiting_attempt = ack_entry
        if ok and timed_out_attempt is not None and timed_out_attempt < waiting_attempt:
            # Explicit success supersedes the earlier attempt's timeout
            # marker exactly like an echo would — the helper takes _ack_lock
            # itself, so it runs outside the critical section below and
            # before the event is set, keeping _ack_prior_timeout visible to
            # the woken publisher's telemetry pop.
            await self._supersede_timed_out(event_id, timed_out_attempt)
        async with self._ack_lock:
            # Re-validate: the waiter may have resolved or been replaced
            # while the snapshot/supersede ran — never write an error or set
            # an event for an entry that is no longer this waiter's.
            entry = self._ack_events.get(event_id)
            if entry is None or entry[0] is not ack_event or entry[0].is_set():
                return
            if not ok:
                self._ack_errors[event_id] = RuntimeError("Peer gossip broker rejected publish")
            # asyncio.Event.set() is synchronous
            entry[0].set()  # ratchet: unawaited-async

    async def _ensure_connection(self, topic: str) -> None:
        """Acquire the per-topic lock and open/reopen the websocket."""
        async with self._connect_lock(topic):
            await self._ensure_connection_unsafe(topic)

    def _auth_scope(self, topic: str) -> str:
        """Auth scope this dialer signs for ``topic`` (#1159, #1255).

        Neither ``gossip_auth_sign_chain_scope`` nor
        ``gossip_auth_require_chain_scope`` set → legacy chain-less scope
        (accepted by old and new servers mid-rollout). Either set → the
        canonical ``channel:<chain>:<topic>`` scope; an unbound dial falls
        back to this node's own ``settings.chain_id``, matching how the
        server resolves a missing ``?chain=`` on a single-chain host.

        ``require`` implies ``sign``: a host whose own server side rejects
        legacy signatures must not hand legacy signatures to its peers.
        """
        if not (settings.gossip_auth_sign_chain_scope or settings.gossip_auth_require_chain_scope):
            return channel_scope(topic)
        return channel_scope(topic, self._chain_id or settings.chain_id)

    def _build_url(self, topic: str) -> str:
        """Dial URL for ``topic`` — base query params preserved, ``chain``
        included when the backend is chain-bound (#1159), ``puback=1`` opts
        the peer into explicit publish acks (#2731)."""
        from urllib.parse import parse_qsl, urlencode, urlunsplit

        query = dict(parse_qsl(self._base_parts.query))
        if self._chain_id:
            query["chain"] = self._chain_id
        query["topic"] = topic
        query["client_id"] = self._client_id
        query["puback"] = "1"
        return urlunsplit(
            (
                self._base_parts.scheme,
                self._base_parts.netloc,
                self._base_parts.path,
                urlencode(query),
                self._base_parts.fragment,
            )
        )

    async def _ensure_connection_unsafe(self, topic: str) -> None:
        existing = self._websockets.get(topic)
        if existing is not None and self._is_websocket_open(existing):
            return
        if existing is not None:
            await self._cleanup_websocket_unsafe(topic)

        # #4500: shared dial backoff. Any fresh dial — subscriber reconnect
        # or publish-driven — must respect the cooloff set by the last
        # failure. Refusing here is what makes publish attempts fail fast
        # instead of stampeding a fresh handshake every consensus round.
        cooloff = self._connect_cooloff_until.get(topic)
        if cooloff is not None and time.monotonic() < cooloff:
            remaining = cooloff - time.monotonic()
            gossip_peer_connection_events_total.labels(
                peer=self._peer_name,
                topic_class=bounded_topic_label(topic),
                event="connect_backoff_skip",
                code_class="none",
            ).inc()
            gossip_event(
                "connect_backoff_skip",
                peer=self._peer_name,
                topic=topic,
                cooloff_remaining_s=round(remaining, 2),
                _level="info",
            )
            raise RuntimeError(
                f"Gossip websocket dial for {topic} skipped: connect backoff active ({remaining:.1f}s remaining)"
            )

        try:
            await self._dial_and_setup_unsafe(topic)
        except Exception:
            # Any escape means no usable connection — engage the shared
            # cooloff. The width doubles per failure (cap 30s) with ±25%
            # jitter so synchronized mesh-wide reconnects do not re-create
            # the storm on a fixed cadence.
            width = self._reconnect_backoff.get(topic, 0.5)
            jittered = width * random.uniform(0.75, 1.25)
            self._connect_cooloff_until[topic] = time.monotonic() + jittered
            self._reconnect_backoff[topic] = min(width * 2, 30.0)
            raise
        self._reconnect_backoff[topic] = 0.5
        self._connect_cooloff_until.pop(topic, None)

    async def _close_orphaned_dial(self, ws: Any) -> None:
        """Best-effort close of a freshly dialed websocket whose setup was
        abandoned (failure or cancellation) before ownership transferred to
        ``self._websockets``/the reader task. Suppresses everything including
        a re-delivered cancellation: teardown of the transport matters more
        than promptness here, and the original exception is re-raised by the
        caller either way."""
        with suppress(BaseException):
            await asyncio.wait_for(asyncio.shield(ws.close()), timeout=2.0)

    async def _dial_and_setup_unsafe(self, topic: str) -> None:
        import websockets

        url = self._build_url(topic)
        connect_t0 = time.monotonic()
        try:
            ws = await websockets.connect(
                url,
                ssl=self._ssl_context,
                ping_interval=20,
                ping_timeout=10,
            )
        except Exception as e:
            code_class = _connect_error_class(e)
            gossip_peer_connection_events_total.labels(
                peer=self._peer_name,
                topic_class=bounded_topic_label(topic),
                event="connect_failed",
                code_class=code_class,
            ).inc()
            gossip_event(
                "connect_failed",
                peer=self._peer_name,
                topic=topic,
                latency_ms=round((time.monotonic() - connect_t0) * 1000.0, 1),
                error=str(e)[:120],
                error_code=code_class,
                _level="info",
            )
            raise RuntimeError(f"Failed to connect to gossip websocket for {topic}: {e}") from e

        # #4526: the whole post-connect handshake phase is guarded as one
        # block, and the guard catches BaseException — not Exception — so a
        # cancellation landing mid-auth (mesh close() cancelling a retry
        # task, peer_publish_timeout expiring on a publish-driven dial) still
        # closes the freshly connected socket. ``except Exception`` let
        # CancelledError escape with the websocket neither closed nor
        # registered in ``self._websockets``: no owner, no reader, nothing
        # ever closed it — when the server later dropped the connection the
        # client fd rotted in CLOSE_WAIT for the life of the process (the
        # Recv-Q>0 leak fingerprint from the #4526 audit).
        try:
            await self._authenticate(topic, ws)
        except BaseException as e:
            await self._close_orphaned_dial(ws)
            if isinstance(e, asyncio.CancelledError):
                raise
            raise RuntimeError(f"Gossip websocket auth failed for {topic}: {e}") from e

        # peer_auth goes out only after the challenge handshake completes:
        # the server's peer_auth_ok/error reply would otherwise land in
        # _authenticate's auth_ok wait slot and be misread as a rejection
        # (#1874 follow-up — stalled fleet consensus gossip).
        try:
            await self._send_peer_auth(ws)
        except BaseException:
            await self._close_orphaned_dial(ws)
            raise

        self._websockets[topic] = ws
        self._readers[topic] = create_task_with_logging(
            self._reader(topic, ws),
            name=f"ws-gossip-reader:{topic}",
        )
        gossip_peer_connection_events_total.labels(
            peer=self._peer_name,
            topic_class=bounded_topic_label(topic),
            event="connected",
            code_class="none",
        ).inc()
        gossip_event(
            "connected",
            peer=self._peer_name,
            topic=topic,
            latency_ms=round((time.monotonic() - connect_t0) * 1000.0, 1),
        )

    async def _send_peer_auth(self, ws: Any) -> None:
        """Send the #1874 peer_auth frame when a credential is configured.

        Fire-and-forget: the server processes frames in order, so this
        precedes every later publish on the socket. An invalid key surfaces
        as a publish rejection, not a handshake failure — subscribe-only use
        of the socket stays valid.
        """
        if not self._api_key:
            return
        await ws.send(json.dumps({"type": "peer_auth", "api_key": self._api_key}))

    async def _authenticate(self, topic: str, ws: Any) -> None:
        """Perform the validator challenge/response handshake if the server requires it."""
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        proposer_id = settings.proposer_id
        proposer_key = settings.proposer_key

        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=settings.gossip_auth_timeout)
        except asyncio.TimeoutError:
            # Server did not send a challenge; proceed without auth.
            logger.debug("No auth challenge from server for %s; proceeding", topic)
            return

        if not raw:
            return

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # If the first message is not JSON, it is real data. We cannot process
            # it here (queue may not exist), but the reader will handle subsequent
            # messages. This preserves backward compatibility.
            logger.debug("Non-JSON first message on %s; skipping auth", topic)
            return

        if data.get("type") != "auth_challenge":
            # Server did not require auth; this is real traffic.
            logger.debug("No auth challenge for %s (got %s); proceeding", topic, data.get("type"))
            return

        if not proposer_id or not proposer_key:
            raise RuntimeError("Server required validator auth but PROPOSER_ID/PROPOSER_KEY not set")

        challenge = data.get("challenge", "")
        timestamp = data.get("timestamp", 0.0)
        # Scope-bound signature (#1128): this auth covers exactly this
        # connection's topic — it cannot be replayed for another. While
        # ``gossip_auth_require_chain_scope`` is off the signature stays on
        # the legacy chain-less scope so pre-#1159 servers keep accepting
        # it; once the Phase-B gate flips, every dialer signs the canonical
        # chain-bound scope matching the server's verification (#1159).
        message = build_auth_message(challenge, proposer_id, timestamp, self._auth_scope(topic))
        signature = sign_consensus_message(message, proposer_key)

        await ws.send(
            json.dumps(
                {
                    "type": "auth_response",
                    "address": canonical_address(proposer_id),
                    "signature": signature,
                    "timestamp": timestamp,
                    "challenge": challenge,
                },
                default=str,
            )
        )

        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=settings.gossip_auth_timeout)
        except asyncio.TimeoutError as e:
            raise RuntimeError("Timeout waiting for auth_ok") from e

        if not raw:
            raise RuntimeError("Empty auth response")

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Invalid auth response: {e}") from e

        if data.get("type") != "auth_ok":
            raise RuntimeError(f"Auth rejected: {data}")

        logger.debug("Authenticated gossip websocket for %s as %s", topic, proposer_id)

    async def _handle_inbound(self, topic: str, raw: Any) -> None:
        """Decode one wire frame and fan it out to this topic's subscribers."""
        if not raw:
            return
        try:
            message = json.loads(raw)
        except (RecursionError, TypeError, ValueError):  # malformed payload JSON decodes to the empty/default branch
            return
        # #2731: explicit publish acks are consumed here — never echoed,
        # never delivered to subscriber queues.
        if isinstance(message, dict) and message.get("type") == "puback":
            await self._handle_puback(topic, message)
            return
        if isinstance(message, dict) and message.get("type") in _CONTROL_FRAME_TYPES:
            return
        if await self._is_echo(topic, message):
            return
        queues = self._queues.get(topic)
        if isinstance(queues, list):
            # Snapshot: unsubscribe mutates the list under _lock.
            for queue in list(queues):
                await queue.put(message)

    async def _reader(self, topic: str, ws: Any) -> None:
        import websockets

        try:
            async for raw in ws:
                await self._handle_inbound(topic, raw)
        except websockets.exceptions.ConnectionClosed as exc:
            # #1308: peer-attributed close record — the churn bursts were
            # unattributable because only the topic was logged.
            gossip_peer_connection_events_total.labels(
                peer=self._peer_name,
                topic_class=bounded_topic_label(topic),
                event="closed",
                code_class=close_code_class(exc.code),
            ).inc()
            from aitbc.aitbc_logging import get_logger

            get_logger(__name__).info(
                "WebSocket gossip connection closed for %s peer=%s: code=%s reason=%s",
                topic,
                self._peer_name,
                exc.code,
                exc.reason,
            )
            gossip_event(
                "closed",
                peer=self._peer_name,
                topic=topic,
                code=exc.code,
                reason=str(exc.reason)[:120],
            )
        except (
            websockets.exceptions.WebSocketException,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            AttributeError,
            LookupError,
        ) as e:
            from aitbc.aitbc_logging import get_logger

            get_logger(__name__).warning("WebSocket gossip reader error for %s peer=%s: %s", topic, self._peer_name, e)
        finally:
            keep_alive = self._running and self._ref_counts.get(topic, 0) > 0
            if keep_alive:
                await self._cleanup_websocket(topic)
                self._schedule_reconnect(topic)
            else:
                await self._cleanup(topic)

    async def _cleanup_websocket(self, topic: str) -> None:
        """Close the websocket and reader task but keep the subscriber queue."""
        async with self._connect_lock(topic):
            await self._cleanup_websocket_unsafe(topic)

    async def _cleanup_websocket_unsafe(self, topic: str) -> None:
        """Close the websocket and reader task; caller must hold the connect lock."""
        ws = self._websockets.pop(topic, None)
        task = self._readers.pop(topic, None)
        if ws:
            with suppress(Exception):
                await ws.close(close_timeout=2.0)
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

    def _schedule_reconnect(self, topic: str) -> None:
        from aitbc.aitbc_logging import get_logger

        if topic in self._reconnecting:
            get_logger(__name__).debug("Reconnect already in progress for websocket gossip topic %s", topic)
            return
        get_logger(__name__).info("Scheduling reconnect for websocket gossip topic %s", topic)
        self._reconnecting.add(topic)
        create_task_with_logging(
            self._reconnect(topic),
            name=f"ws-gossip-reconnect:{topic}",
        )

    async def _reconnect(self, topic: str) -> None:
        """Reconnect a persistent subscriber topic with exponential backoff."""
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        reschedule = False
        try:
            if not self._running or self._ref_counts.get(topic, 0) <= 0:
                return
            cooloff = self._connect_cooloff_until.get(topic)
            if cooloff is not None:
                # #4500: sleep out the shared cooloff the last dial failure
                # set (already jittered there) — one timing source for both
                # reconnects and publish probes.
                delay = max(cooloff - time.monotonic(), 0.05)
            else:
                # First probe after a drop: jitter the width so a mesh-wide
                # simultaneous drop (hub restart) does not redial in lockstep.
                delay = self._reconnect_backoff.get(topic, 0.5) * random.uniform(0.75, 1.25)
            # #1308: reconnect attempt telemetry — attempts/delay/outcome per peer.
            gossip_peer_reconnect_delay_seconds.labels(peer=self._peer_name, topic_class=bounded_topic_label(topic)).observe(
                delay
            )
            gossip_peer_reconnect_attempts_total.labels(
                peer=self._peer_name, topic_class=bounded_topic_label(topic), outcome="attempt"
            ).inc()
            logger.info("WebSocket gossip reconnect for %s peer=%s after %ss", topic, self._peer_name, delay)
            gossip_event(
                "reconnect_attempt",
                peer=self._peer_name,
                topic=topic,
                delay_s=delay,
                _level="info",
            )
            sleep_t0 = time.monotonic()
            await asyncio.sleep(delay)
            sleep_overshoot = time.monotonic() - sleep_t0 - delay
            if self._ref_counts.get(topic, 0) <= 0:
                return
            await self._ensure_connection(topic)
            self._reconnect_backoff[topic] = 0.5
            gossip_peer_reconnect_attempts_total.labels(
                peer=self._peer_name, topic_class=bounded_topic_label(topic), outcome="success"
            ).inc()
            gossip_event(
                "reconnect_ok",
                peer=self._peer_name,
                topic=topic,
                sleep_overshoot_s=round(max(sleep_overshoot, 0.0), 3),
                _level="info",
            )
        except (
            websockets.exceptions.WebSocketException,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            AttributeError,
            LookupError,
        ) as e:
            # #4500: backoff growth now happens in the dial layer
            # (_ensure_connection_unsafe) at failure time, shared with the
            # publish path — this loop only schedules the next attempt.
            gossip_peer_reconnect_attempts_total.labels(
                peer=self._peer_name, topic_class=bounded_topic_label(topic), outcome="failed"
            ).inc()
            logger.warning("WebSocket gossip reconnect failed for %s peer=%s: %s", topic, self._peer_name, e)
            gossip_event(
                "reconnect_failed",
                peer=self._peer_name,
                topic=topic,
                next_delay_s=self._reconnect_backoff[topic],
                error=str(e)[:120],
                _level="info",
            )
            reschedule = True
        finally:
            # Discard before scheduling: the next task must own the marker,
            # otherwise the nested schedule is suppressed and retries stop.
            self._reconnecting.discard(topic)
            if reschedule:
                self._schedule_reconnect(topic)

    async def _cleanup(self, topic: str) -> None:
        lock = self._connect_lock(topic)
        async with lock:
            await self._cleanup_websocket_unsafe(topic)
            # #3835 (MEM-GOSSIP-TOPIC-STATE-1): drop the per-topic connect
            # lock once the topic is fully unsubscribed so distinct topics
            # do not accumulate lock objects for the process lifetime.
            # Deleting the dict entry is safe even if another task still
            # holds this lock object — ``async with`` keeps working on the
            # held object; the only hazard is a *queued* acquirer: it holds
            # a reference to the popped lock while new callers get a fresh
            # one, which would break mutual exclusion for
            # ``_ensure_connection_unsafe``. ``asyncio.Lock._waiters`` holds
            # every blocked acquirer (a woken waiter's future stays in the
            # deque until it resumes), so an empty/dequeued-only-cancelled
            # waiter list means no other task can still reach this object.
            # Between this check and the ``async with`` release there is no
            # await, so no new acquirer can slip in.
            waiters = getattr(lock, "_waiters", None)
            has_waiters = waiters is not None and any(not w.cancelled() for w in waiters)
            if self._connect_locks.get(topic) is lock and not has_waiters:
                self._connect_locks.pop(topic, None)
        async with self._lock:
            self._queues.pop(topic, None)
            self._ref_counts.pop(topic, None)
            self._reconnect_backoff.pop(topic, None)

    async def publish(self, topic: str, message: Any) -> None:
        if not self._running:
            raise RuntimeError("Websocket backend not started")
        await self._publish_with_ack(topic, message, retry=True)

    def _emit_attempt_telemetry(
        self,
        *,
        topic: str,
        topic_class: str,
        msg_id: str,
        attempt: int,
        outcome: str,
        ack_latency: float | None,
        failure: BaseException | None,
        retry: bool,
        prior_timed_out_attempt: int | None,
        publish_t0: float,
    ) -> None:
        """Best-effort publish telemetry for one attempt. The whole body is
        guarded: a telemetry failure must never change publish control flow."""
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        try:
            attempt_age_ms = round((time.monotonic() - publish_t0) * 1000.0, 1)
            gossip_peer_publish_attempts_total.labels(
                peer=self._peer_name, topic_class=topic_class, attempt=str(attempt), outcome=outcome
            ).inc()
            if outcome == "ack":
                if ack_latency is not None:
                    gossip_peer_publish_ack_seconds.labels(peer=self._peer_name, topic_class=topic_class).observe(ack_latency)
                gossip_peer_publish_terminal_total.labels(peer=self._peer_name, topic_class=topic_class, outcome="acked").inc()
                gossip_event(
                    "publish_ack",
                    peer=self._peer_name,
                    topic=topic,
                    event_id=msg_id,
                    attempt=attempt,
                    ack_latency_ms=round(ack_latency * 1000.0, 1) if ack_latency is not None else None,
                    prior_timed_out_attempt=prior_timed_out_attempt,
                    attempt_age_ms=attempt_age_ms,
                )
            else:
                gossip_event(
                    "publish_attempt_failed",
                    peer=self._peer_name,
                    topic=topic,
                    event_id=msg_id,
                    attempt=attempt,
                    outcome=outcome,
                    attempt_age_ms=attempt_age_ms,
                    error=str(failure)[:120] if failure else None,
                    _level="info",
                )
                if not retry:
                    gossip_peer_publish_terminal_total.labels(
                        peer=self._peer_name, topic_class=topic_class, outcome="failed"
                    ).inc()
                    gossip_event(
                        "publish_failed",
                        peer=self._peer_name,
                        topic=topic,
                        event_id=msg_id,
                        attempts=attempt,
                        outcome=outcome,
                        attempt_age_ms=attempt_age_ms,
                        _level="warning",
                    )
        except (ValueError, TypeError, AttributeError, RuntimeError, OSError) as telemetry_exc:
            logger.debug("Gossip publish telemetry failed for %s: %s", topic, telemetry_exc)

    async def _publish_with_ack(
        self,
        topic: str,
        message: Any,
        *,
        retry: bool,
        _attempt: int = 1,
        _publish_t0: float | None = None,
    ) -> None:
        """Publish a message and wait for its ack before returning.

        The ack is an explicit ``puback`` frame when the peer negotiated
        ``?puback=1`` (#2731), else the server echo — whichever resolves the
        wait first. ``puback`` reports broker acceptance only (dedup/enqueue
        success), not durability or downstream delivery; the echo remains
        the fallback for peers that do not send one.

        If the ack does not arrive within ``_ack_timeout`` seconds the send is
        considered lost, the connection is torn down and (for ``retry=True``)
        the message is resent once.

        #1308: every attempt is measured — send→ack latency, timeout vs late
        ack, retry delay, attempt age and terminal outcome — all keyed by the
        deterministic message id so a single publish is reconstructable
        across attempts and nodes. There is no explicit publish deadline in
        this backend; ``attempt_age_ms`` records elapsed time since the first
        attempt so consumers can compare against their own cap (e.g. the
        mesh 30 s peer-publish timeout).
        """
        from aitbc.aitbc_logging import get_logger

        logger = get_logger(__name__)
        if _publish_t0 is None:
            _publish_t0 = time.monotonic()
        # #3874: both derivations are memoized per message object, so the
        # retry attempt below and every sibling peer backend sharing this
        # publish reuse them instead of re-digesting / re-serializing.
        msg_id = _cached_message_id(topic, message)
        topic_class = bounded_topic_label(topic)
        ack_event = asyncio.Event()
        outcome = "error"
        ack_latency: float | None = None
        failure: BaseException | None = None
        ack_wait_reached = False
        try:
            # #3874: serialize ONCE per publish — the cached payload is the
            # exact ``json.dumps(message, default=str)`` wire form and is
            # shared by every peer backend publishing this same object.
            payload = _cached_wire_payload(message)
            async with self._connect_lock(topic):
                # #2731: register INSIDE the connect lock — a concurrent
                # publish of the identical message must not overwrite this
                # waiter's entry while it is still in flight.
                async with self._ack_lock:
                    self._ack_events[msg_id] = (ack_event, _attempt)
                await self._ensure_connection_unsafe(topic)
                await self._record_sent(msg_id)
                ws = self._websockets[topic]
                send_t0 = time.monotonic()
                await ws.send(payload)
                logger.debug("Published websocket message for %s; awaiting ack", topic)
                ack_wait_reached = True
                await asyncio.wait_for(ack_event.wait(), timeout=self._ack_timeout)
                async with self._ack_lock:
                    rejection = self._ack_errors.pop(msg_id, None)
                if rejection is not None:
                    raise rejection
                ack_latency = time.monotonic() - send_t0
                outcome = "ack"
        except asyncio.TimeoutError as e:
            # Only the ack wait counts as ack_timeout — a connect/send timeout
            # is a transport error, not a missing echo.
            outcome = "ack_timeout" if ack_wait_reached else "error"
            failure = e
        except (
            websockets.exceptions.WebSocketException,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            AttributeError,
            LookupError,
        ) as e:
            outcome = "error"
            failure = e
        finally:
            async with self._ack_lock:
                # Remove only THIS waiter's entry: a concurrent identical
                # publish may already have registered its own after the
                # connect lock was released — popping blindly would strand it.
                entry = self._ack_events.get(msg_id)
                if entry is not None and entry[0] is ack_event:
                    del self._ack_events[msg_id]
                    self._ack_errors.pop(msg_id, None)

        # --- telemetry (outside the connect lock; never blocks the send path).
        # Metric/event emission is wrapped defensively inside the helper: a
        # telemetry failure must not change publish control flow. Bookkeeping
        # below (timeout marker, terminal raise, retry) stays outside the guard.
        async with self._ack_lock:
            prior_timed_out_attempt = self._ack_prior_timeout.pop(msg_id, None)
        self._emit_attempt_telemetry(
            topic=topic,
            topic_class=topic_class,
            msg_id=msg_id,
            attempt=_attempt,
            outcome=outcome,
            ack_latency=ack_latency,
            failure=failure,
            retry=retry,
            prior_timed_out_attempt=prior_timed_out_attempt,
            publish_t0=_publish_t0,
        )

        if outcome == "ack":
            return

        # Missing-vs-late bookkeeping: a timed-out ack may still echo later —
        # _is_echo counts it via _ack_timeouts attributed to the attempt
        # recorded here. Errors tear the connection down so no late echo is
        # expected on that socket.
        if outcome == "ack_timeout":
            async with self._ack_lock:
                self._ack_timeouts[msg_id] = (_attempt, time.monotonic())
        if not retry:
            raise RuntimeError(f"WebSocket gossip publish/ack failed for {topic}: {failure}") from failure
        logger.info(
            "WebSocket gossip publish/ack failed for %s peer=%s attempt=%s (will retry once): %s",
            topic,
            self._peer_name,
            _attempt,
            failure,
        )
        cleanup_t0 = time.monotonic()
        await self._cleanup_websocket(topic)
        retry_delay_s = time.monotonic() - cleanup_t0
        gossip_peer_publish_retry_delay_seconds.labels(peer=self._peer_name, topic_class=topic_class).observe(retry_delay_s)
        gossip_event(
            "publish_retry",
            peer=self._peer_name,
            topic=topic,
            event_id=msg_id,
            attempt=_attempt,
            next_attempt=_attempt + 1,
            retry_delay_ms=round(retry_delay_s * 1000.0, 1),
            attempt_age_ms=round((time.monotonic() - _publish_t0) * 1000.0, 1),
            _level="info",
        )
        await self._publish_with_ack(topic, message, retry=False, _attempt=_attempt + 1, _publish_t0=_publish_t0)

    async def subscribe(self, topic: str, max_queue_size: int = 100) -> TopicSubscription:
        if not self._running:
            raise RuntimeError("Websocket backend not started")
        await self._ensure_connection(topic)
        async with self._lock:
            self._ref_counts[topic] = self._ref_counts.get(topic, 0) + 1
            queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
            self._queues.setdefault(topic, []).append(queue)

        def _unsubscribe() -> None:
            create_task_with_logging(
                self._do_unsubscribe(topic, queue),
                name=f"ws-gossip-unsub:{topic}",
            )

        return TopicSubscription(topic=topic, queue=queue, _unsubscribe=_unsubscribe)

    async def _do_unsubscribe(self, topic: str, queue: asyncio.Queue[Any]) -> None:
        async with self._lock:
            self._ref_counts[topic] = max(0, self._ref_counts.get(topic, 0) - 1)
            queues = self._queues.get(topic)
            if isinstance(queues, list) and queue in queues:
                queues.remove(queue)
            if self._ref_counts.get(topic, 0) > 0:
                return
        await self._cleanup(topic)

    async def health(self) -> dict[str, Any]:
        """#1711: every ref-counted topic must have an open websocket —
        a dead link means subscriptions silently starve."""
        subscribed = [t for t, n in self._ref_counts.items() if n > 0]
        missing = [
            t for t in subscribed if self._websockets.get(t) is None or not self._is_websocket_open(self._websockets[t])
        ]
        if missing:
            return {"ok": False, "detail": f"topics without open ws: {missing}", "topics": subscribed}
        return {"ok": True, "topics": subscribed}

    async def peer_status(self) -> dict[str, Any]:
        """#2417: this backend dials exactly one peer endpoint — report it.

        ``connected`` uses the same rule as ``health()``: every ref-counted
        (subscribed) topic must hold an open websocket, and at least one
        subscription must exist — a backend that never subscribed has no
        live link to report.
        """
        subscribed = sorted(t for t, n in self._ref_counts.items() if n > 0)
        open_topics = sum(
            1 for t in subscribed if self._websockets.get(t) is not None and self._is_websocket_open(self._websockets[t])
        )
        connected = self._running and bool(subscribed) and open_topics == len(subscribed)
        return {
            "peers": [
                {
                    "name": self._peer_name,
                    "url": self._base_url,
                    "connected": connected,
                    "topics": subscribed,
                }
            ],
            "configured": 1,
            "running": self._running,
        }

    async def shutdown(self) -> None:
        self._running = False
        topics = list(self._websockets.keys())
        for topic in topics:
            try:
                await asyncio.wait_for(self._cleanup(topic), timeout=5.0)
            except asyncio.TimeoutError:
                from aitbc.aitbc_logging import get_logger

                logger = get_logger(__name__)
                logger.warning("WebSocket cleanup for %s timed out; leaving connection", topic)
            except (
                websockets.exceptions.WebSocketException,
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                AttributeError,
                LookupError,
            ) as e:
                from aitbc.aitbc_logging import get_logger

                logger = get_logger(__name__)
                logger.warning("WebSocket cleanup for %s raised: %s", topic, e)
