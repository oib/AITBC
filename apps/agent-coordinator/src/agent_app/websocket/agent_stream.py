"""
WebSocket streaming for real-time agent messaging
Provides real-time message delivery and presence tracking
Includes automatic handler triggering for PING, REQUEST_COINS, etc.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

if TYPE_CHECKING:
    from ..services.agent_auth import AgentPrincipal

from aitbc.aitbc_logging import get_logger

# re-exported; coin-grant tests patch agent_stream.TransactionService (#3406: FAUCET_*-only)
from aitbc.crypto import FaucetTransactionService as TransactionService  # noqa: F401

from ..config import settings

logger = get_logger(__name__)

#: Reserved topic carrying presence frames. Agents opt in by subscribing to
#: it on the message stream; presence-stream connections are subscribed
#: implicitly. Presence updates no longer fan out to every connection (#3422).
PRESENCE_TOPIC = "presence"

#: Per-connection inbound WS frame limit over a sliding window — the HTTP
#: broadcast route is rate-limited but stream frames were not (#3422).
WS_FRAME_LIMIT = 60
WS_FRAME_WINDOW_SECONDS = 60.0

#: Per-recipient send timeout for fan-out broadcasts — a stuck reader is
#: dropped instead of stalling every recipient behind it (#3422).
BROADCAST_SEND_TIMEOUT_SECONDS = 5.0

#: #3881: an ``agent_inboxes`` key for an agent that never connects (or
#: whose last queued mail is this old) is evicted by the hourly hygiene
#: sweep. Queued AgentMessages carry their own ``ttl`` (default 300s), so
#: mail idle this long would be dropped as expired on delivery anyway.
OFFLINE_INBOX_TTL_SECONDS = 24 * 3600.0

#: Stream names. Connections are keyed per ``(agent_id, stream)`` so the
#: message and presence streams coexist — before #3426 a second stream
#: evicted the first and its ``finally`` teardown wiped the replacement's
#: topics and wallet binding.
MESSAGES_STREAM = "messages"
PRESENCE_STREAM = "presence"

#: Connection registry key: ``(agent_id, stream)``.
ConnKey = tuple[str, str]

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and sqlite ledger errors, JSON/request decode (ValueError/TypeError/
# KeyError/AttributeError), lazy backend imports, websocket RuntimeErrors,
# and outbound HTTP (httpx). Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ImportError,
    RuntimeError,
    sqlite3.Error,
    httpx.HTTPError,
)


def _get_approval_strategy():
    """Get the configured approval strategy (v0.5.9 §3).

    Returns the strategy instance based on COIN_APPROVAL_MODE env var.
    Moved from hermes_service.handlers.request_coins_handler.
    """
    from ..services.approval import AIApprovalStrategy, AutomaticApprovalStrategy, ManualApprovalStrategy

    coordinator_url = os.getenv("AGENT_COORDINATOR_URL", os.getenv("HERMES_COORDINATOR_URL", "http://localhost:8107"))
    agent_id = os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator"))
    approval_mode = os.getenv("COIN_APPROVAL_MODE", "manual").lower()
    if approval_mode == "automatic":
        return AutomaticApprovalStrategy(coordinator_url, agent_id), approval_mode
    elif approval_mode == "ai":
        return AIApprovalStrategy(coordinator_url, agent_id), approval_mode
    else:
        return ManualApprovalStrategy(coordinator_url, agent_id), approval_mode


class ConnectionManager:
    """Manages WebSocket connections for agents"""

    def __init__(self) -> None:
        # #3426: every per-connection map is keyed by (agent_id, stream) —
        # an agent may hold one message stream and one presence stream at
        # once. ``agent_inboxes`` stays per-agent: queued mail belongs to
        # the agent, not to a socket.
        self.active_connections: dict[ConnKey, WebSocket] = {}
        self.topic_subscriptions: dict[str, set[ConnKey]] = {}
        self.agent_topics: dict[ConnKey, set[str]] = {}
        self.message_handlers: dict[str, list[Callable[[dict[str, Any], ConnectionManager, WebSocket], Any]]] = {}
        self.agent_inboxes: dict[str, list[dict[str, Any]]] = {}
        # #3881: monotonic last-activity per inbox key. A key is only popped
        # on full disconnect today, so a receiver_id that never connects
        # pins its dict entry forever — the timestamp lets the hourly
        # sweep evict idle never-connected keys.
        self._inbox_last_seen: dict[str, float] = {}
        self.message_storage: Any | None = None
        # v2.0 B1: the principal each connection authenticated as (auth_type only —
        # the credential itself is never stored).
        self.connection_auth: dict[ConnKey, str] = {}
        # Phase C: the principal's registry-bound wallet per connection — a
        # public identity address, not a credential. ``request_coins_handler``
        # binds the payout destination to it in enforce mode.
        self.connection_wallets: dict[ConnKey, str] = {}
        # #3422: whether each connection's principal is admin — the WS-side
        # input to the broadcast/presence gate (mirrors authorize_admin_scope).
        self.connection_admin: dict[ConnKey, bool] = {}
        # #3422: sliding-window inbound frame timestamps per connection.
        self._frame_window: dict[ConnKey, deque[float]] = {}

    def _conn_keys(self, agent_id: str) -> list[ConnKey]:
        """All live connection keys for ``agent_id`` (any stream)."""
        return [key for key in self.active_connections if key[0] == agent_id]

    def is_agent_connected(self, agent_id: str) -> bool:
        """True when the agent holds at least one stream."""
        return any(key[0] == agent_id for key in self.active_connections)

    def has_stream(self, agent_id: str, stream: str) -> bool:
        """True when the agent holds ``stream`` specifically."""
        return (agent_id, stream) in self.active_connections

    def _preferred_conn(self, agent_id: str) -> ConnKey | None:
        """The socket agent-directed mail should use: messages stream first."""
        for stream in (MESSAGES_STREAM, PRESENCE_STREAM):
            key = (agent_id, stream)
            if key in self.active_connections:
                return key
        conns = self._conn_keys(agent_id)
        return conns[0] if conns else None

    def conn_key_for_websocket(self, websocket: WebSocket) -> ConnKey | None:
        """Registry key owning ``websocket``, or None when unregistered."""
        for key, ws in self.active_connections.items():
            if ws is websocket:
                return key
        return None

    def wallet_for(self, agent_id: str, websocket: WebSocket | None = None) -> str | None:
        """Authenticated wallet bound to the calling connection.

        Resolves by socket identity first (the wallet gate must judge the
        connection the frame actually arrived on); falls back to the
        agent's messages-stream wallet for callers without a live socket.
        """
        if websocket is not None:
            key = self.conn_key_for_websocket(websocket)
            if key is not None:
                return self.connection_wallets.get(key)
        for stream in (MESSAGES_STREAM, PRESENCE_STREAM):
            wallet = self.connection_wallets.get((agent_id, stream))
            if wallet:
                return wallet
        return None

    async def connect(
        self,
        websocket: WebSocket,
        agent_id: str,
        principal: AgentPrincipal | None = None,
        *,
        stream: str = MESSAGES_STREAM,
    ) -> None:
        """Accept a WebSocket connection from an agent on ``stream``."""
        key = (agent_id, stream)
        if key in self.active_connections:
            # Close any stale connection on the same (agent, stream) before
            # replacing it, so the socket does not remain half-open and the
            # old task can exit cleanly. A different stream is untouched.
            old_websocket = self.active_connections[key]
            try:
                await old_websocket.close()
            except _OPS_ERRORS as e:
                logger.warning("Error closing old WebSocket for %s: %s", agent_id, e)
        # #3427: the endpoint accepts the socket up front so the first-frame
        # auth exchange can run before the stream registers — accept is
        # skipped when the socket is already CONNECTED.
        if websocket.application_state != WebSocketState.CONNECTED:
            await websocket.accept()
        self.active_connections[key] = websocket
        self.agent_topics[key] = set()
        # #3446: never WIPE agent_inboxes here — connect() runs before
        # deliver_queued_messages(), and resetting the inbox made the offline
        # queue undeliverable. setdefault only materializes the empty key; it
        # cannot destroy queued entries.
        self.agent_inboxes.setdefault(agent_id, [])
        self._touch_inbox(agent_id)
        # deliver_queued_messages() in handle_message_stream, so resetting the
        # inbox made the offline queue undeliverable. Entries queued while
        # the agent was offline drain on this connect; disconnect() still
        # pops the key.
        if principal is not None:
            self.connection_auth[key] = principal.auth_type
            self.connection_admin[key] = principal.is_admin
            if principal.wallet:
                self.connection_wallets[key] = principal.wallet
            else:
                self.connection_wallets.pop(key, None)
            logger.info(
                "Agent %s connected via WebSocket %s (principal=%s auth_type=%s)",
                agent_id,
                stream,
                principal.agent_id,
                principal.auth_type,
            )
        else:
            self.connection_auth.pop(key, None)
            self.connection_admin.pop(key, None)
            self.connection_wallets.pop(key, None)
            logger.info("Agent %s connected via WebSocket %s", agent_id, stream)
        await websocket.send_json(
            {
                "type": "connection_established",
                "agent_id": agent_id,
                "stream": stream,
                "timestamp": datetime.now(UTC).isoformat(),
                "message": "WebSocket listener active - handlers will be triggered in real-time",
            }
        )
        # Persisted subscriptions restore on the message stream only — the
        # presence stream is presence-only, and restoring on both would
        # double-deliver every topic frame to the agent.
        if stream == MESSAGES_STREAM:
            await self._load_subscriptions(agent_id, key)

    async def _load_subscriptions(self, agent_id: str, key: ConnKey) -> None:
        """Restore persisted topic subscriptions when an agent connects."""
        if not self.message_storage:
            return
        try:
            subscriptions = await self.message_storage.get_subscriptions(agent_id)
            for sub in subscriptions:
                topic = sub.get("topic")
                if topic:
                    # sync method
                    self.subscribe(agent_id, topic, stream=key[1])  # ratchet: unawaited-async
                    logger.info("Restored subscription %s for %s", topic, agent_id)
        except _OPS_ERRORS as e:
            logger.warning("Could not load subscriptions for %s: %s", agent_id, e)

    async def disconnect(
        self,
        agent_id: str,
        stream: str | None = None,
        websocket: WebSocket | None = None,
    ) -> None:
        """Remove connection(s) and close the underlying WebSocket(s).

        ``stream`` + ``websocket`` removes only that stream's socket, and
        only while it is still the registered one — a stale handler's
        ``finally`` cannot evict the replacement that reconnected under the
        same ``(agent_id, stream)`` key (#3426). With neither argument every
        stream of the agent is dropped (admin kick / key rotation).
        """
        if stream is not None:
            keys = [(agent_id, stream)]
        elif websocket is not None:
            key = self.conn_key_for_websocket(websocket)
            keys = [key] if key is not None else []
        else:
            keys = self._conn_keys(agent_id)
        for key in keys:
            registered = self.active_connections.get(key)
            if registered is None:
                continue
            if websocket is not None and registered is not websocket:
                # The slot was re-taken by a newer connection — leave its
                # topics, auth maps and socket alone.
                continue
            try:
                await registered.close()
            except _OPS_ERRORS as e:
                logger.warning("Error closing WebSocket for %s: %s", agent_id, e)
            del self.active_connections[key]
            for topic in self.agent_topics.pop(key, set()):
                self._drop_topic_member(topic, key)
            self.connection_auth.pop(key, None)
            self.connection_admin.pop(key, None)
            self.connection_wallets.pop(key, None)
            self._frame_window.pop(key, None)
        if not self._conn_keys(agent_id):
            self.agent_inboxes.pop(agent_id, None)
            self._inbox_last_seen.pop(agent_id, None)
        logger.info("Agent %s disconnected from WebSocket", agent_id)

    def _touch_inbox(self, agent_id: str) -> None:
        """Stamp inbox activity — called on connect and on every enqueue."""
        self._inbox_last_seen[agent_id] = time.monotonic()

    def note_inbox_activity(self, agent_id: str) -> None:
        """Public touch for the offline-queue writer in protocols/communication."""
        self._touch_inbox(agent_id)

    def sweep_stale_inboxes(self, *, now: float | None = None, ttl_seconds: float = OFFLINE_INBOX_TTL_SECONDS) -> int:
        """Evict ``agent_inboxes`` keys for agents with no live connection (#3881).

        A key is stale when its last activity is older than ``ttl_seconds``
        — or when it carries no timestamp at all (every writer stamps, so
        an unstamped key is by definition untracked). Connected agents are
        never swept: their key is popped by ``disconnect`` on the last
        stream anyway. Returns the number of keys evicted.
        """
        now = time.monotonic() if now is None else now
        stale = [
            agent_id
            for agent_id in self.agent_inboxes
            if not self._conn_keys(agent_id) and now - self._inbox_last_seen.get(agent_id, 0.0) > ttl_seconds
        ]
        for agent_id in stale:
            self.agent_inboxes.pop(agent_id, None)
            self._inbox_last_seen.pop(agent_id, None)
        if stale:
            logger.info("Evicted %s stale agent inbox(es): %s", len(stale), stale[:10])
        return len(stale)

    async def send_personal_message(self, message: dict[str, Any], agent_id: str) -> bool:
        """Send a message to a specific agent's preferred stream."""
        key = self._preferred_conn(agent_id)
        if key is None:
            return False
        websocket = self.active_connections[key]
        try:
            await websocket.send_json(message)
            return True
        except _OPS_ERRORS as e:
            logger.error("Error sending message to %s: %s", agent_id, e)
            await self.disconnect(agent_id, stream=key[1], websocket=websocket)
            return False

    async def broadcast(self, message: dict[str, Any], topic: str | None = None) -> None:
        """Broadcast message to all agents or topic subscribers.

        Topic recipients are connection keys — each subscribed socket gets
        the frame once. An agent-wide broadcast reaches each agent's
        preferred stream. Recipients are snapshotted before fan-out — a
        failed send disconnects its recipient, which mutates the live
        subscription sets; iterating a copy plus concurrent sends with a
        per-recipient timeout keeps one stuck reader from stalling (or
        crashing) the whole fan-out (#3422).
        """
        if topic:
            recipients = [key for key in self.topic_subscriptions.get(topic, set()) if key in self.active_connections]
        else:
            recipients = [
                key for agent_id in self.get_connected_agents() if (key := self._preferred_conn(agent_id)) is not None
            ]
        results = await asyncio.gather(
            *(self._send_broadcast_to(key, message) for key in recipients),
            return_exceptions=True,
        )
        for key, result in zip(recipients, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("Broadcast send to %s raised: %s", key, result)
        logger.info("Broadcast message to %s connections (topic: %s)", len(recipients), topic)

    async def _send_broadcast_to(self, key: ConnKey, message: dict[str, Any]) -> None:
        """One broadcast recipient connection: bounded send, drop the stuck reader."""
        websocket = self.active_connections.get(key)
        if websocket is None:
            return
        try:
            await asyncio.wait_for(websocket.send_json(message), timeout=BROADCAST_SEND_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning(
                "Broadcast send to %s timed out after %.1fs — disconnecting",
                key,
                BROADCAST_SEND_TIMEOUT_SECONDS,
            )
            await self.disconnect(key[0], stream=key[1], websocket=websocket)
        except _OPS_ERRORS as e:
            logger.warning("Broadcast send to %s failed: %s — disconnecting", key, e)
            await self.disconnect(key[0], stream=key[1], websocket=websocket)

    def allow_frame(self, agent_id: str, stream: str = MESSAGES_STREAM) -> bool:
        """Sliding-window per-connection inbound frame limit (#3422)."""
        key = (agent_id, stream)
        now = time.monotonic()
        window = self._frame_window.setdefault(key, deque())
        cutoff = now - WS_FRAME_WINDOW_SECONDS
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= WS_FRAME_LIMIT:
            return False
        window.append(now)
        return True

    def ws_admin_allowed(self, agent_id: str, action: str, stream: str = MESSAGES_STREAM) -> bool:
        """WS-side mirror of ``authorize_admin_scope`` for stream frames (#3422).

        Same mode semantics as the HTTP gate: ``disabled`` allows all;
        ``advisory`` rejects anonymous senders but logs-and-allows a
        non-admin principal; ``enforce`` requires ``is_admin``. Returns a
        bool instead of raising — a denied frame drops the action, never
        the stream.
        """
        mode = settings.agent_msg_signature_mode
        if mode == "disabled":
            return True
        is_admin = self.connection_admin.get((agent_id, stream))
        if is_admin:
            return True
        if is_admin is None or mode == "enforce":
            return False
        logger.warning(
            "scope_mismatch action=%s_ws agent_id=%s auth_type=%s mode=%s — enforce would deny",
            action,
            agent_id,
            self.connection_auth.get((agent_id, stream), "unknown"),
            mode,
        )
        return True

    def subscribe(self, agent_id: str, topic: str, stream: str | None = None) -> None:
        """Subscribe a connection to topic.

        ``stream`` scopes the subscription to that one socket; without it
        every live connection of the agent subscribes (the HTTP
        subscribe endpoint's agent-level semantics, #3426).
        """
        keys = [(agent_id, stream)] if stream is not None else self._conn_keys(agent_id)
        for key in keys:
            if key not in self.active_connections:
                continue
            self.agent_topics.setdefault(key, set()).add(topic)
            self.topic_subscriptions.setdefault(topic, set()).add(key)
        logger.info("Agent %s subscribed to topic %s", agent_id, topic)

    def unsubscribe(self, agent_id: str, topic: str, stream: str | None = None) -> None:
        """Unsubscribe connection(s) from topic — mirror of ``subscribe``."""
        keys = [(agent_id, stream)] if stream is not None else self._conn_keys(agent_id)
        for key in keys:
            if key in self.agent_topics:
                self.agent_topics[key].discard(topic)
            self._drop_topic_member(topic, key)
        logger.info("Agent %s unsubscribed from topic %s", agent_id, topic)

    def _drop_topic_member(self, topic: str, key: ConnKey) -> None:
        """Remove ``key`` from a topic's subscriber set, evicting the topic
        key once its last subscriber leaves — the dict otherwise grows per
        distinct topic ever invented (#3904)."""
        if topic in self.topic_subscriptions:
            self.topic_subscriptions[topic].discard(key)
            if not self.topic_subscriptions[topic]:
                del self.topic_subscriptions[topic]

    def get_connected_agents(self) -> list[str]:
        """Get list of connected agent IDs (one entry per agent)."""
        return list(dict.fromkeys(key[0] for key in self.active_connections))

    def get_topic_subscribers(self, topic: str) -> set[str]:
        """Get the agent IDs subscribed to a topic."""
        return {key[0] for key in self.topic_subscriptions.get(topic, set())}

    def register_handler(
        self, message_type: str, handler: Callable[[dict[str, Any], ConnectionManager, WebSocket], Any]
    ) -> None:
        """Register a message handler for specific message type"""
        if message_type not in self.message_handlers:
            self.message_handlers[message_type] = []
        self.message_handlers[message_type].append(handler)
        logger.info("Registered handler for message type: %s", message_type)

    async def trigger_handlers(self, message: dict[str, Any], websocket: WebSocket) -> dict[str, Any]:
        """Trigger all registered handlers for the message type"""
        content = message.get("content", "")
        message_type = "unknown"
        if isinstance(content, str) and content.strip():
            # Exact-token dispatch on the first whitespace-separated token —
            # substring matching fired PING on "STOPPING" and crashed the
            # stream on non-str content (#3433).
            token = content.strip().upper().split(maxsplit=1)[0]
            if token in ("PING", "REQUEST_COINS", "HELLO"):
                message_type = token
        handlers = self.message_handlers.get(message_type, [])
        results = []
        for handler in handlers:
            try:
                result = await handler(message, self, websocket)
                results.append({"handler": handler.__name__, "result": result, "success": True})
            except _OPS_ERRORS as e:
                logger.error("Handler error: %s", e)
                results.append({"handler": handler.__name__, "error": str(e), "success": False})
        return {"message_type": message_type, "handlers_triggered": len(handlers), "results": results}

    async def deliver_queued_messages(self, agent_id: str) -> None:
        """Deliver queued messages when agent connects"""
        if agent_id in self.agent_inboxes and self.agent_inboxes[agent_id]:
            queued_messages = self.agent_inboxes[agent_id].copy()
            self.agent_inboxes[agent_id].clear()
            for message in queued_messages:
                await self.send_personal_message(message, agent_id)
            logger.info("Delivered %s queued messages to %s", len(queued_messages), agent_id)


class AgentStreamHandler:
    """WebSocket handler for agent message streaming"""

    def __init__(self, connection_manager: ConnectionManager) -> None:
        self.connection_manager = connection_manager

    async def handle_message_stream(
        self, websocket: WebSocket, agent_id: str, principal: AgentPrincipal | None = None
    ) -> None:
        """Handle WebSocket message stream for an agent"""
        await self.connection_manager.connect(websocket, agent_id, principal, stream=MESSAGES_STREAM)
        await self.connection_manager.deliver_queued_messages(agent_id)
        try:
            while True:
                # #3904: frame size is bounded by the uvicorn ws_max_size=1MiB
                # set on this app's entrypoint (#3903) — receive_json cannot
                # see a larger frame, so no per-message cap is needed here.
                data = await websocket.receive_json()
                await self._check_frame_rate(websocket, agent_id, MESSAGES_STREAM)
                await self._dispatch_stream_message(websocket, agent_id, data)
        except WebSocketDisconnect:
            pass
        except _OPS_ERRORS as e:
            logger.error("Error in message stream for %s: %s", agent_id, e)
        finally:
            # Runs on every exit path — an unexpected error propagates after
            # cleanup instead of leaving a stale entry in active_connections.
            # Guarded: only this socket's slot is removed, so a reconnect
            # that already took the (agent, stream) key is untouched (#3426).
            await self.connection_manager.disconnect(agent_id, stream=MESSAGES_STREAM, websocket=websocket)

    async def _check_frame_rate(self, websocket: WebSocket, agent_id: str, stream: str) -> None:
        """Enforce the per-connection frame limit; over-limit drops the stream (#3422)."""
        if self.connection_manager.allow_frame(agent_id, stream):
            return
        logger.warning("WS frame rate limit exceeded for %s — disconnecting", agent_id)
        try:
            await websocket.send_json(
                {
                    "type": "error",
                    "detail": "rate_limited",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        except _OPS_ERRORS:
            pass
        raise WebSocketDisconnect()

    async def _dispatch_stream_message(self, websocket: WebSocket, agent_id: str, data: Any) -> None:
        """Handle one inbound stream message for ``agent_id``.

        Dispatches on ``data["type"]``: subscribe/unsubscribe update the
        topic maps and ack; ``message`` triggers handlers, acks, and forwards
        to the recipient; ``broadcast`` fans out to the topic; ``heartbeat``
        acks; anything else logs a warning.
        """
        if not isinstance(data, dict):
            return
        message_type = data.get("type", "message")
        payload = data.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        if message_type == "subscribe":
            topic = payload.get("topic")
            if topic:
                # sync method
                self.connection_manager.subscribe(agent_id, topic, stream=MESSAGES_STREAM)  # ratchet: unawaited-async
                await websocket.send_json(
                    {"type": "subscription_confirmed", "topic": topic, "timestamp": datetime.now(UTC).isoformat()}
                )
        elif message_type == "unsubscribe":
            topic = payload.get("topic")
            if topic:
                # sync method
                self.connection_manager.unsubscribe(agent_id, topic, stream=MESSAGES_STREAM)  # ratchet: unawaited-async
                await websocket.send_json(
                    {"type": "unsubscription_confirmed", "topic": topic, "timestamp": datetime.now(UTC).isoformat()}
                )
        elif message_type == "message":
            await self._handle_message_frame(websocket, agent_id, data, payload)
        elif message_type == "broadcast":
            await self._handle_broadcast_frame(websocket, agent_id, payload)
        elif message_type == "heartbeat":
            await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now(UTC).isoformat()})
        else:
            logger.warning("Unknown message type: %s", message_type)

    async def _handle_message_frame(
        self, websocket: WebSocket, agent_id: str, data: dict[str, Any], payload: dict[str, Any]
    ) -> None:
        """``message`` frames: run handlers, ack, forward to the recipient."""
        message_data = {
            "sender_id": agent_id,
            "content": payload.get("content", ""),
            "recipient_id": payload.get("recipient_id"),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        handler_results = await self.connection_manager.trigger_handlers(message_data, websocket)
        await websocket.send_json(
            {
                "type": "handler_acknowledgment",
                "message_id": data.get("id"),
                "handler_results": handler_results,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        recipient_id = payload.get("recipient_id")
        if recipient_id:
            forward_data = {
                "type": "message",
                "sender_id": agent_id,
                "recipient_id": recipient_id,
                "content": payload.get("content"),
                "timestamp": datetime.now(UTC).isoformat(),
            }
            await self.connection_manager.send_personal_message(forward_data, recipient_id)

    async def _handle_broadcast_frame(self, websocket: WebSocket, agent_id: str, payload: dict[str, Any]) -> None:
        """``broadcast`` frames: admin-gated fan-out to the topic.

        #3422: same admin gate as POST /messages/broadcast — a
        self-registered agent must not fan arbitrary frames out to
        every connected agent.
        """
        if not self.connection_manager.ws_admin_allowed(agent_id, "broadcast"):
            await websocket.send_json(
                {
                    "type": "broadcast_denied",
                    "reason": "admin_required",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return
        topic = payload.get("topic")
        broadcast_data = {
            "type": "broadcast",
            "sender_id": agent_id,
            "content": payload.get("content"),
            "topic": topic,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        await self.connection_manager.broadcast(broadcast_data, topic)

    async def handle_presence_stream(
        self, websocket: WebSocket, agent_id: str, principal: AgentPrincipal | None = None
    ) -> None:
        """Handle WebSocket presence stream for an agent"""
        await self.connection_manager.connect(websocket, agent_id, principal, stream=PRESENCE_STREAM)
        # sync method
        # #3422: presence updates fan out only to presence subscribers —
        # this stream opts its own connection in implicitly.
        self.connection_manager.subscribe(agent_id, PRESENCE_TOPIC, stream=PRESENCE_STREAM)  # ratchet: unawaited-async
        # #3424: the connected-agent list is operator surface — admins see
        # everyone, other principals get a self-only projection.
        admin_viewer = principal is not None and principal.is_admin

        def _visible_agents() -> list[str]:
            return self.connection_manager.get_connected_agents() if admin_viewer else [agent_id]

        try:
            await websocket.send_json(
                {
                    "type": "presence_update",
                    "agent_id": agent_id,
                    "status": "online",
                    "connected_agents": _visible_agents(),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            while True:
                data = await websocket.receive_json()
                await self._check_frame_rate(websocket, agent_id, PRESENCE_STREAM)
                message_type = data.get("type", "presence")
                if message_type == "presence":
                    presence_data = {
                        "type": "presence_update",
                        "agent_id": agent_id,
                        "status": data.get("status", "online"),
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                    await self.connection_manager.broadcast(presence_data, PRESENCE_TOPIC)
                elif message_type == "get_agents":
                    await websocket.send_json(
                        {
                            "type": "agents_list",
                            "agents": _visible_agents(),
                            "timestamp": datetime.now(UTC).isoformat(),
                        }
                    )
                elif message_type == "heartbeat":
                    await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now(UTC).isoformat()})
        except WebSocketDisconnect:
            await self.connection_manager.disconnect(agent_id, stream=PRESENCE_STREAM, websocket=websocket)
            # Offline only when no presence socket remains — a reconnect
            # that already took the slot must not see a flap (#3426).
            if not self.connection_manager.has_stream(agent_id, PRESENCE_STREAM):
                offline_data = {
                    "type": "presence_update",
                    "agent_id": agent_id,
                    "status": "offline",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
                await self.connection_manager.broadcast(offline_data, PRESENCE_TOPIC)
        except _OPS_ERRORS as e:
            logger.error("Error in presence stream for %s: %s", agent_id, e)
        finally:
            # Idempotent — also covers unexpected errors that propagate.
            await self.connection_manager.disconnect(agent_id, stream=PRESENCE_STREAM, websocket=websocket)


_connection_manager: ConnectionManager | None = None


def get_connection_manager() -> ConnectionManager:
    """Get global connection manager"""
    global _connection_manager
    if _connection_manager is None:
        _connection_manager = ConnectionManager()
        _register_builtin_handlers(_connection_manager)
    return _connection_manager


async def ping_handler(message: dict[str, Any], connection_manager: ConnectionManager, websocket: WebSocket) -> dict[str, Any]:
    """Handle PING messages with automatic PONG response"""
    sender = message.get("sender_id", "unknown")
    recipient = message.get("recipient_id", "unknown")
    logger.info("PING received from %s, triggering PONG", sender)
    pong_message = {
        "type": "PONG",
        "sender": recipient,
        "recipient": sender,
        "content": f"PONG from {recipient}",
        "timestamp": datetime.now(UTC).isoformat(),
        "original_message_id": message.get("id"),
    }
    await connection_manager.send_personal_message(pong_message, sender)
    return {"action": "pong_sent", "recipient": sender, "original_ping": message.get("id")}


async def hello_handler(
    message: dict[str, Any], connection_manager: ConnectionManager, websocket: WebSocket
) -> dict[str, Any]:
    """Handle HELLO messages"""
    sender = message.get("sender_id", "unknown")
    logger.info("HELLO received from %s", sender)
    return {"action": "hello_acknowledged", "sender": sender}


# re-exported; coin-grant tests drive agent_stream.<name>


from .agent_stream_coins import (  # noqa: F401
    INITIAL_COIN_AMOUNT,
    _AGENT_DB_SCHEMA,
    _AGENT_DB_COMPAT_COLUMNS,
    _AGENT_DB_OPEN_ATTEMPTS,
    _has_received_initial_coins,
    _submit_transaction,
    _ensure_agent_db_columns,
    _agent_db_conn,
    _claim_budget_gate,
    _budgeted_claim_coin_request,
    _finish_claimed_coin_request,
    _record_pending_coin_request,
    _wallet_match,
    _parse_coin_request,
    _pending_coin_response,
    _wallet_mismatch_response,
    _sign_submit_claim,
    _grant_confirmation,
    _repeat_coin_request,
    _first_coin_request,
    request_coins_handler,
)


def _register_builtin_handlers(connection_manager: ConnectionManager) -> None:
    """Register built-in message handlers"""
    connection_manager.register_handler("PING", ping_handler)
    connection_manager.register_handler("HELLO", hello_handler)
    connection_manager.register_handler("REQUEST_COINS", request_coins_handler)
    logger.info("Built-in handlers registered: PING, HELLO, REQUEST_COINS")
