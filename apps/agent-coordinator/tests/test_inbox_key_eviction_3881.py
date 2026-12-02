"""#3881 pins: agent_inboxes keys for never-connected agents are evicted.

``ConnectionManager.agent_inboxes`` is keyed per receiver_id; before this
fix a key was only popped when that agent connected and then fully
disconnected, so a receiver_id that never connects pinned its dict entry
(and up to 100 queued messages) forever. The fix stamps last-activity per
key (connect + every offline enqueue) and ``sweep_stale_inboxes`` — run on
the hourly hygiene cadence — evicts keys for agents with no live
connection whose activity is older than ``OFFLINE_INBOX_TTL_SECONDS``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_app.protocols import communication as communication_module
from agent_app.protocols.communication import AgentMessage, CommunicationProtocol, MessageType, Priority
from agent_app.websocket.agent_stream import OFFLINE_INBOX_TTL_SECONDS, ConnectionManager


def _ws() -> MagicMock:
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    return ws


class TestInboxActivityStamping:
    """Every inbox writer refreshes the per-key activity timestamp."""

    @pytest.mark.asyncio
    async def test_connect_stamps_inbox_activity(self):
        cm = ConnectionManager()
        await cm.connect(_ws(), "agent-a")
        assert "agent-a" in cm._inbox_last_seen

    @pytest.mark.asyncio
    async def test_offline_enqueue_stamps_inbox_activity(self, monkeypatch):
        cm = MagicMock()
        cm.send_personal_message = AsyncMock(return_value=False)
        cm.agent_inboxes = {}
        monkeypatch.setattr(communication_module, "get_connection_manager", lambda: cm)
        # note_inbox_activity lands on the mock; verify the call contract.
        protocol = CommunicationProtocol("agent-001")
        await protocol.send_message(
            AgentMessage(
                sender_id="agent-001",
                receiver_id="agent-offline",
                message_type=MessageType.DIRECT,
                priority=Priority.NORMAL,
                payload={},
            )
        )
        cm.note_inbox_activity.assert_called_once_with("agent-offline")

    @pytest.mark.asyncio
    async def test_full_disconnect_clears_stamp(self):
        cm = ConnectionManager()
        ws = _ws()
        await cm.connect(ws, "agent-a")
        await cm.disconnect("agent-a", websocket=ws)
        assert "agent-a" not in cm.agent_inboxes
        assert "agent-a" not in cm._inbox_last_seen


class TestSweepStaleInboxes:
    """Idle never-connected keys are evicted; fresh and connected keys stay."""

    def test_stale_never_connected_key_evicted(self):
        cm = ConnectionManager()
        cm.agent_inboxes["agent-old"] = [{"type": "message", "id": "m1"}]
        cm._inbox_last_seen["agent-old"] = 1000.0

        evicted = cm.sweep_stale_inboxes(now=1000.0 + OFFLINE_INBOX_TTL_SECONDS + 1)

        assert evicted == 1
        assert "agent-old" not in cm.agent_inboxes
        assert "agent-old" not in cm._inbox_last_seen

    def test_fresh_key_survives(self):
        cm = ConnectionManager()
        cm.agent_inboxes["agent-new"] = [{"type": "message", "id": "m1"}]
        cm._inbox_last_seen["agent-new"] = 5000.0

        evicted = cm.sweep_stale_inboxes(now=5000.0 + OFFLINE_INBOX_TTL_SECONDS - 1)

        assert evicted == 0
        assert cm.agent_inboxes["agent-new"]

    def test_unstamped_key_is_stale(self):
        """Every writer stamps; an unstamped key is untracked and evictable."""
        cm = ConnectionManager()
        cm.agent_inboxes["agent-legacy"] = [{"type": "message", "id": "m1"}]

        evicted = cm.sweep_stale_inboxes(now=OFFLINE_INBOX_TTL_SECONDS + 1)

        assert evicted == 1
        assert "agent-legacy" not in cm.agent_inboxes

    @pytest.mark.asyncio
    async def test_connected_agent_key_never_swept(self):
        cm = ConnectionManager()
        ws = _ws()
        await cm.connect(ws, "agent-live")
        # Even with an ancient stamp the live connection protects the key.
        cm._inbox_last_seen["agent-live"] = 0.0

        evicted = cm.sweep_stale_inboxes(now=OFFLINE_INBOX_TTL_SECONDS * 10)

        assert evicted == 0
        assert "agent-live" in cm.agent_inboxes

    def test_mixed_sweep_evicts_only_stale(self):
        cm = ConnectionManager()
        now = 10_000.0
        cm.agent_inboxes.update(
            {
                "stale": [{"id": "s"}],
                "fresh": [{"id": "f"}],
            }
        )
        cm._inbox_last_seen.update({"stale": now - OFFLINE_INBOX_TTL_SECONDS - 1, "fresh": now})

        assert cm.sweep_stale_inboxes(now=now) == 1
        assert list(cm.agent_inboxes) == ["fresh"]
