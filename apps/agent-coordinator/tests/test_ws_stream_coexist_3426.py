"""#3426 pins: WS connections keyed per (agent_id, stream).

Before the fix ``active_connections`` was keyed by ``agent_id`` alone, so
opening ``/presence/stream`` evicted ``/messages/stream`` (and vice
versa), and a handler's ``finally: disconnect(agent_id)`` removed the
replacement socket's topics, auth maps and wallet binding. These tests pin
the per-(agent, stream) contract: both streams coexist, a stale handler
cannot evict its replacement, and per-stream teardown leaves the sibling
stream's state alone.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.websockets import WebSocketDisconnect

from agent_app.services.agent_auth import AgentPrincipal
from agent_app.websocket.agent_stream import (
    MESSAGES_STREAM,
    PRESENCE_STREAM,
    AgentStreamHandler,
    ConnectionManager,
)

WALLET = "0x" + "ab" * 20


def _principal(agent_id: str, *, wallet: str | None = None) -> AgentPrincipal:
    return AgentPrincipal(agent_id=agent_id, auth_type="jwt", wallet=wallet)


def _ws() -> MagicMock:
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    ws.receive_json = AsyncMock(side_effect=WebSocketDisconnect())
    return ws


def _frames(ws: MagicMock, frame_type: str) -> int:
    return sum(1 for c in ws.send_json.await_args_list if c.args and c.args[0].get("type") == frame_type)


class TestStreamCoexistence:
    """One agent holds a message stream and a presence stream at once."""

    @pytest.mark.asyncio
    async def test_both_streams_registered(self):
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()

        await cm.connect(ws_msg, "agent-a", _principal("agent-a"), stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", _principal("agent-a"), stream=PRESENCE_STREAM)

        assert cm.active_connections[("agent-a", MESSAGES_STREAM)] is ws_msg
        assert cm.active_connections[("agent-a", PRESENCE_STREAM)] is ws_pres
        assert cm.get_connected_agents() == ["agent-a"]
        assert cm.is_agent_connected("agent-a")
        assert cm.has_stream("agent-a", MESSAGES_STREAM)
        assert cm.has_stream("agent-a", PRESENCE_STREAM)

    @pytest.mark.asyncio
    async def test_same_stream_reconnect_replaces_only_that_stream(self):
        cm = ConnectionManager()
        ws_msg1, ws_msg2, ws_pres = _ws(), _ws(), _ws()

        await cm.connect(ws_msg1, "agent-a", stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        await cm.connect(ws_msg2, "agent-a", stream=MESSAGES_STREAM)

        ws_msg1.close.assert_awaited_once()  # stale same-stream socket closed
        assert cm.active_connections[("agent-a", MESSAGES_STREAM)] is ws_msg2
        assert cm.active_connections[("agent-a", PRESENCE_STREAM)] is ws_pres

    @pytest.mark.asyncio
    async def test_stale_disconnect_cannot_evict_replacement(self):
        """The old handler's ``finally`` must not remove the new socket."""
        cm = ConnectionManager()
        ws_old, ws_new = _ws(), _ws()

        await cm.connect(ws_old, "agent-a", stream=MESSAGES_STREAM)
        await cm.connect(ws_new, "agent-a", stream=MESSAGES_STREAM)  # reconnect takes the key

        # The superseded handler exits late and disconnects with ITS socket.
        await cm.disconnect("agent-a", stream=MESSAGES_STREAM, websocket=ws_old)

        assert cm.active_connections[("agent-a", MESSAGES_STREAM)] is ws_new
        ws_new.close.assert_not_awaited()


class TestPerStreamTeardown:
    """Disconnecting one stream leaves the sibling's state untouched."""

    @pytest.mark.asyncio
    async def test_presence_disconnect_preserves_message_stream(self):
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()
        principal = _principal("agent-a", wallet=WALLET)

        await cm.connect(ws_msg, "agent-a", principal, stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", principal, stream=PRESENCE_STREAM)
        cm.subscribe("agent-a", "jobs", stream=MESSAGES_STREAM)

        await cm.disconnect("agent-a", stream=PRESENCE_STREAM, websocket=ws_pres)

        assert ("agent-a", PRESENCE_STREAM) not in cm.active_connections
        assert cm.active_connections[("agent-a", MESSAGES_STREAM)] is ws_msg
        assert cm.agent_topics[("agent-a", MESSAGES_STREAM)] == {"jobs"}
        assert ("agent-a", MESSAGES_STREAM) in cm.topic_subscriptions["jobs"]
        assert cm.connection_wallets[("agent-a", MESSAGES_STREAM)] == WALLET
        assert cm.agent_inboxes["agent-a"] == []  # agent still connected — inbox kept

    @pytest.mark.asyncio
    async def test_last_stream_disconnect_clears_agent_state(self):
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()
        principal = _principal("agent-a", wallet=WALLET)

        await cm.connect(ws_msg, "agent-a", principal, stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", principal, stream=PRESENCE_STREAM)
        cm.subscribe("agent-a", "jobs", stream=MESSAGES_STREAM)
        cm.agent_inboxes["agent-a"] = [{"type": "message"}]

        await cm.disconnect("agent-a")  # admin kick — every stream

        assert cm.active_connections == {}
        assert not cm.is_agent_connected("agent-a")
        assert "agent-a" not in cm.agent_inboxes
        assert ("agent-a", MESSAGES_STREAM) not in cm.topic_subscriptions.get("jobs", set())
        assert cm.connection_wallets == {}

    @pytest.mark.asyncio
    async def test_presence_handler_finally_preserves_message_stream(self):
        """End-to-end: the presence handler's finally can't hurt messages."""
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)
        ws_msg, ws_pres = _ws(), _ws()
        principal = _principal("agent-a", wallet=WALLET)

        await cm.connect(ws_msg, "agent-a", principal, stream=MESSAGES_STREAM)
        cm.subscribe("agent-a", "jobs", stream=MESSAGES_STREAM)
        ws_pres.receive_json = AsyncMock(side_effect=WebSocketDisconnect())

        await handler.handle_presence_stream(ws_pres, "agent-a", principal)

        assert ("agent-a", MESSAGES_STREAM) in cm.active_connections
        assert cm.agent_topics[("agent-a", MESSAGES_STREAM)] == {"jobs"}
        assert cm.connection_wallets[("agent-a", MESSAGES_STREAM)] == WALLET
        assert ("agent-a", PRESENCE_STREAM) not in cm.active_connections


class TestDeliveryRouting:
    """Agent-directed frames land on the right socket(s)."""

    @pytest.mark.asyncio
    async def test_personal_message_prefers_messages_stream(self):
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()

        await cm.connect(ws_msg, "agent-a", stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        ws_msg.send_json.reset_mock()
        ws_pres.send_json.reset_mock()

        assert await cm.send_personal_message({"type": "message", "content": "hi"}, "agent-a") is True

        assert _frames(ws_msg, "message") == 1
        assert _frames(ws_pres, "message") == 0

    @pytest.mark.asyncio
    async def test_personal_message_reaches_presence_only_agent(self):
        cm = ConnectionManager()
        ws_pres = _ws()

        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        ws_pres.send_json.reset_mock()

        assert await cm.send_personal_message({"type": "message", "content": "hi"}, "agent-a") is True
        assert _frames(ws_pres, "message") == 1

    @pytest.mark.asyncio
    async def test_agent_wide_broadcast_delivers_once_per_agent(self):
        """Both streams open → the agent gets the frame exactly once."""
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()

        await cm.connect(ws_msg, "agent-a", stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        ws_msg.send_json.reset_mock()
        ws_pres.send_json.reset_mock()

        await cm.broadcast({"type": "broadcast", "content": "all"})

        assert _frames(ws_msg, "broadcast") == 1
        assert _frames(ws_pres, "broadcast") == 0

    @pytest.mark.asyncio
    async def test_topic_broadcast_reaches_each_subscribed_socket(self):
        """A topic subscribed on both streams delivers to both sockets."""
        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()

        await cm.connect(ws_msg, "agent-a", stream=MESSAGES_STREAM)
        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        cm.subscribe("agent-a", "jobs", stream=MESSAGES_STREAM)
        cm.subscribe("agent-a", "jobs", stream=PRESENCE_STREAM)
        ws_msg.send_json.reset_mock()
        ws_pres.send_json.reset_mock()

        await cm.broadcast({"type": "broadcast", "content": "job"}, topic="jobs")

        assert _frames(ws_msg, "broadcast") == 1
        assert _frames(ws_pres, "broadcast") == 1

    @pytest.mark.asyncio
    async def test_presence_topic_reaches_only_presence_stream(self):
        """Implicit presence subscription lives on the presence socket only."""
        from agent_app.websocket.agent_stream import PRESENCE_TOPIC

        cm = ConnectionManager()
        ws_msg, ws_pres = _ws(), _ws()

        await cm.connect(ws_msg, "agent-a", stream=MESSAGES_STREAM)
        # What handle_presence_stream does on connect: presence stream +
        # implicit PRESENCE_TOPIC subscription on that socket only.
        await cm.connect(ws_pres, "agent-a", stream=PRESENCE_STREAM)
        cm.subscribe("agent-a", PRESENCE_TOPIC, stream=PRESENCE_STREAM)
        ws_msg.send_json.reset_mock()
        ws_pres.send_json.reset_mock()

        await cm.broadcast({"type": "presence_update", "agent_id": "agent-b", "status": "online"}, topic=PRESENCE_TOPIC)

        assert _frames(ws_msg, "presence_update") == 0
        assert _frames(ws_pres, "presence_update") == 1
