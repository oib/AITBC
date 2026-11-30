"""#3446 pins: offline WS queue survives connect, is bounded, status is honest.

``ConnectionManager.connect()`` used to reset ``agent_inboxes[agent_id] = []``
before ``deliver_queued_messages()`` ran, so every message queued for an
offline agent was silently wiped on reconnect. The queue also grew without
bound for agents that never came back, and ``/ws/status`` reported those
stale counts as pending. These tests pin the fixed contract: connect leaves
the inbox alone, the queue drains on connect, enqueue is capped drop-oldest,
and the status route reports the real pending set.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.protocols import communication as communication_module
from agent_app.protocols.communication import (
    MAX_QUEUED_MESSAGES_PER_AGENT,
    AgentMessage,
    CommunicationProtocol,
    MessageType,
    Priority,
)
from agent_app.routers import websocket as websocket_router
from agent_app.websocket.agent_stream import ConnectionManager


def _ws() -> MagicMock:
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    return ws


def _queued(agent_id: str, count: int) -> list[dict]:
    return [{"type": "message", "id": f"{agent_id}-q{i}", "payload": {"i": i}} for i in range(count)]


class TestOfflineQueueSurvivesConnect:
    """connect() must not wipe messages queued while the agent was offline."""

    @pytest.mark.asyncio
    async def test_connect_preserves_and_delivers_queued(self):
        cm = ConnectionManager()
        cm.agent_inboxes["agent-x"] = _queued("agent-x", 3)
        ws = _ws()

        await cm.connect(ws, "agent-x")
        await cm.deliver_queued_messages("agent-x")

        sent = [c.args[0] for c in ws.send_json.await_args_list if c.args and c.args[0].get("type") == "message"]
        assert [m["id"] for m in sent] == ["agent-x-q0", "agent-x-q1", "agent-x-q2"]
        assert cm.agent_inboxes["agent-x"] == []

    @pytest.mark.asyncio
    async def test_connect_without_queue_still_works(self):
        cm = ConnectionManager()
        ws = _ws()

        await cm.connect(ws, "agent-y")
        await cm.deliver_queued_messages("agent-y")

        assert "agent-y" not in cm.agent_inboxes or cm.agent_inboxes["agent-y"] == []
        ws.accept.assert_awaited_once()


class TestQueueBound:
    """Enqueue for a never-connecting agent drops oldest past the cap."""

    @pytest.mark.asyncio
    async def test_offline_enqueue_drops_oldest_at_cap(self, monkeypatch):
        cm = MagicMock()
        cm.send_personal_message = AsyncMock(return_value=False)
        cm.agent_inboxes = {}
        monkeypatch.setattr(communication_module, "get_connection_manager", lambda: cm)

        protocol = CommunicationProtocol("agent-001")
        for i in range(MAX_QUEUED_MESSAGES_PER_AGENT + 5):
            await protocol.send_message(
                AgentMessage(
                    sender_id="agent-001",
                    receiver_id="agent-offline",
                    message_type=MessageType.DIRECT,
                    priority=Priority.NORMAL,
                    payload={"i": i},
                )
            )

        queue = cm.agent_inboxes["agent-offline"]
        assert len(queue) == MAX_QUEUED_MESSAGES_PER_AGENT
        # Oldest five dropped — the tail is the freshest five.
        assert [m["payload"]["i"] for m in queue[-5:]] == list(
            range(MAX_QUEUED_MESSAGES_PER_AGENT, MAX_QUEUED_MESSAGES_PER_AGENT + 5)
        )
        assert queue[0]["payload"]["i"] == 5


class TestStatusReportsRealQueue:
    """/ws/status queued_messages reflects the genuine pending set."""

    def test_status_counts_match_inbox(self, monkeypatch):
        from agent_app.config import settings
        from agent_app.services.agent_auth import AgentPrincipal

        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")

        cm = ConnectionManager()
        cm.agent_inboxes["agent-z"] = _queued("agent-z", 2)
        monkeypatch.setattr(websocket_router, "get_connection_manager", lambda: cm)

        app = FastAPI()
        app.include_router(websocket_router.router)
        client = TestClient(app)

        principal = AgentPrincipal(agent_id="agent-001", auth_type="shared_key", is_admin=False)
        app.dependency_overrides[websocket_router.require_agent] = lambda: principal
        try:
            resp = client.get("/api/v1/agent/ws/status")
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 200
        assert resp.json()["queued_messages"] == {"agent-z": 2}
