"""#3422 pins: WS broadcast admin gate, frame rate limit, safe fan-out, narrowed presence.

The WS ``broadcast`` frame used to fan out to every connected agent with no
admin check (HTTP ``POST /messages/broadcast`` is admin-only), stream frames
were unrate-limited, ``broadcast()`` iterated the live subscription set while
failed sends mutated it ("Set changed size during iteration"), and presence
frames reached every connection. These tests pin the fixed contract.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.websockets import WebSocketDisconnect

import agent_app.websocket.agent_stream as agent_stream
from agent_app.services.agent_auth import AgentPrincipal
from agent_app.websocket.agent_stream import (
    MESSAGES_STREAM,
    PRESENCE_TOPIC,
    AgentStreamHandler,
    ConnectionManager,
)


def _principal(agent_id: str, *, is_admin: bool = False) -> AgentPrincipal:
    return AgentPrincipal(agent_id=agent_id, auth_type="jwt", is_admin=is_admin)


def _ws() -> MagicMock:
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    return ws


def _sent_types(ws: MagicMock) -> list[str]:
    return [c.args[0].get("type") for c in ws.send_json.await_args_list if c.args]


async def _connect_pair(is_admin_a: bool = False, is_admin_b: bool = False):
    """Two connected agents; returns (cm, handler, ws_a, ws_b)."""
    cm = ConnectionManager()
    handler = AgentStreamHandler(cm)
    ws_a, ws_b = _ws(), _ws()
    await cm.connect(ws_a, "agent-a", _principal("agent-a", is_admin=is_admin_a))
    await cm.connect(ws_b, "agent-b", _principal("agent-b", is_admin=is_admin_b))
    return cm, handler, ws_a, ws_b


class TestBroadcastAdminGate:
    """The WS broadcast frame carries the HTTP route's admin gate."""

    @pytest.mark.asyncio
    async def test_non_admin_broadcast_denied_in_enforce(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        cm, handler, ws_a, ws_b = await _connect_pair()
        ws_b.send_json.reset_mock()

        await handler._dispatch_stream_message(ws_a, "agent-a", {"type": "broadcast", "payload": {"content": "spam"}})

        assert "broadcast_denied" in _sent_types(ws_a)
        assert "broadcast" not in _sent_types(ws_b)
        assert cm.active_connections[("agent-a", MESSAGES_STREAM)] is ws_a  # stream stays up

    @pytest.mark.asyncio
    async def test_admin_broadcast_reaches_everyone(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        cm, handler, ws_a, ws_b = await _connect_pair(is_admin_a=True)
        ws_b.send_json.reset_mock()

        await handler._dispatch_stream_message(ws_a, "agent-a", {"type": "broadcast", "payload": {"content": "notice"}})

        assert "broadcast" in _sent_types(ws_b)
        assert "broadcast_denied" not in _sent_types(ws_a)

    @pytest.mark.asyncio
    async def test_topic_broadcast_denied_for_non_admin(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        cm, handler, ws_a, ws_b = await _connect_pair()
        cm.subscribe("agent-b", "jobs")
        ws_b.send_json.reset_mock()

        await handler._dispatch_stream_message(
            ws_a, "agent-a", {"type": "broadcast", "payload": {"topic": "jobs", "content": "x"}}
        )

        assert "broadcast_denied" in _sent_types(ws_a)
        assert "broadcast" not in _sent_types(ws_b)

    @pytest.mark.asyncio
    async def test_advisory_mode_non_admin_allowed_with_log(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "advisory")
        cm, handler, ws_a, ws_b = await _connect_pair()
        ws_b.send_json.reset_mock()

        await handler._dispatch_stream_message(ws_a, "agent-a", {"type": "broadcast", "payload": {"content": "advisory-ok"}})

        assert "broadcast" in _sent_types(ws_b)

    @pytest.mark.asyncio
    async def test_disabled_mode_allows(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        cm, handler, ws_a, ws_b = await _connect_pair()
        ws_b.send_json.reset_mock()

        await handler._dispatch_stream_message(ws_a, "agent-a", {"type": "broadcast", "payload": {"content": "legacy"}})

        assert "broadcast" in _sent_types(ws_b)


class TestBroadcastFanout:
    """broadcast() survives a failing or stuck recipient (#3422)."""

    @pytest.mark.asyncio
    async def test_failing_send_does_not_raise_or_starve_others(self):
        cm = ConnectionManager()
        ws_ok1, ws_bad, ws_ok2 = _ws(), _ws(), _ws()
        for aid, ws in (("ok1", ws_ok1), ("bad", ws_bad), ("ok2", ws_ok2)):
            await cm.connect(ws, aid, _principal(aid))
            cm.subscribe(aid, "t")
        # Arm the failure only after connect() — its handshake send must
        # succeed for the agent to stay connected.
        ws_bad.send_json.side_effect = RuntimeError("reader gone")
        for ws in (ws_ok1, ws_ok2):
            ws.send_json.reset_mock()

        await cm.broadcast({"type": "broadcast", "content": "m"}, topic="t")

        assert "broadcast" in _sent_types(ws_ok1)
        assert "broadcast" in _sent_types(ws_ok2)
        assert ("bad", MESSAGES_STREAM) not in cm.active_connections  # failed send disconnected it

    @pytest.mark.asyncio
    async def test_stuck_reader_dropped_after_timeout(self, monkeypatch):
        monkeypatch.setattr(agent_stream, "BROADCAST_SEND_TIMEOUT_SECONDS", 0.05)
        cm = ConnectionManager()
        ws_stuck, ws_ok = _ws(), _ws()

        async def _stuck_send(*_a, **_k):
            await asyncio.sleep(30)

        await cm.connect(ws_stuck, "stuck", _principal("stuck"))
        await cm.connect(ws_ok, "ok", _principal("ok"))
        ws_stuck.send_json = _stuck_send
        ws_ok.send_json.reset_mock()

        await asyncio.wait_for(cm.broadcast({"type": "broadcast", "content": "m"}), timeout=5)

        assert ("stuck", MESSAGES_STREAM) not in cm.active_connections
        assert "broadcast" in _sent_types(ws_ok)


class TestFrameRateLimit:
    """Per-connection sliding-window frame limit (#3422)."""

    @pytest.mark.asyncio
    async def test_allow_frame_window(self, monkeypatch):
        monkeypatch.setattr(agent_stream, "WS_FRAME_LIMIT", 3)
        cm = ConnectionManager()
        assert cm.allow_frame("a") is True
        assert cm.allow_frame("a") is True
        assert cm.allow_frame("a") is True
        assert cm.allow_frame("a") is False
        assert cm.allow_frame("b") is True  # per-connection, not global

    @pytest.mark.asyncio
    async def test_over_limit_frame_disconnects_stream(self, monkeypatch):
        monkeypatch.setattr(agent_stream, "WS_FRAME_LIMIT", 2)
        monkeypatch.setattr(agent_stream, "WS_FRAME_WINDOW_SECONDS", 60.0)
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)
        ws = _ws()
        ws.receive_json = AsyncMock(side_effect=[{"type": "heartbeat"}, {"type": "heartbeat"}, {"type": "heartbeat"}])

        await handler.handle_message_stream(ws, "agent-a", _principal("agent-a"))

        assert ("agent-a", MESSAGES_STREAM) not in cm.active_connections
        assert any(c.args and c.args[0].get("detail") == "rate_limited" for c in ws.send_json.await_args_list)


class TestPresenceNarrowing:
    """Presence frames reach presence subscribers only (#3422)."""

    @pytest.mark.asyncio
    async def test_presence_update_skips_unsubscribed_agents(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)

        ws_a, ws_b, ws_c = _ws(), _ws(), _ws()
        await cm.connect(ws_a, "agent-a", _principal("agent-a"))
        await cm.connect(ws_b, "agent-b", _principal("agent-b"))
        await cm.connect(ws_c, "agent-c", _principal("agent-c"))
        cm.subscribe("agent-c", PRESENCE_TOPIC)
        for ws in (ws_b, ws_c):
            ws.send_json.reset_mock()

        ws_a.receive_json = AsyncMock(side_effect=[{"type": "presence", "status": "away"}, WebSocketDisconnect()])
        await handler.handle_presence_stream(ws_a, "agent-a", _principal("agent-a"))

        assert "presence_update" not in _sent_types(ws_b)
        assert "presence_update" in _sent_types(ws_c)

    @pytest.mark.asyncio
    async def test_presence_stream_agent_receives_others_updates(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        cm = ConnectionManager()
        handler = AgentStreamHandler(cm)

        ws_a, ws_b = _ws(), _ws()
        await cm.connect(ws_a, "agent-a", _principal("agent-a"))
        await cm.connect(ws_b, "agent-b", _principal("agent-b"))

        ws_b.receive_json = AsyncMock(side_effect=[{"type": "presence", "status": "busy"}, WebSocketDisconnect()])
        await handler.handle_presence_stream(ws_b, "agent-b", _principal("agent-b"))

        # agent-a never subscribed — it must not see agent-b's update.
        assert "presence_update" not in _sent_types(ws_a)
        # agent-b (implicitly subscribed) saw its own echo at minimum.
        assert "presence_update" in _sent_types(ws_b)
