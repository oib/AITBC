"""#3447 pins: dead protocol surface stays removed; /send validates task_* payloads.

``MessageProcessor.start_processing`` was a 10 ms polling loop over a queue
nothing ever enqueued to, and the protocols package carried a large
production-dead surface (router, queue, balancer, hierarchical/P2P
protocols, message templates, coordination/status/discovery/consensus
wrappers). The typed delegation schemas existed but ``POST /send`` never
applied them. These tests pin the fixed contract: the dead surface stays
gone, lifespan wires no processor task, and malformed ``task_*`` payloads
are rejected with 422 before anything is stored or delivered.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_app.protocols.communication as communication_module
import agent_app.protocols.message_types as message_types_module
from agent_app import state
from agent_app.routers import messages as messages_router

_DEAD_MESSAGE_TYPES = [
    "MessageStatus",
    "RoutingStrategy",
    "DeliveryMode",
    "RoutingRule",
    "CoordinationMessage",
    "StatusMessage",
    "DiscoveryMessage",
    "ConsensusMessage",
    "MessageRouter",
    "LoadBalancer",
    "MessageQueue",
    "MessageProcessor",
    "create_coordination_message",
    "create_status_message",
    "create_discovery_message",
    "create_consensus_message",
]

_DEAD_COMMUNICATION = [
    "HierarchicalProtocol",
    "PeerToPeerProtocol",
    "MessageTemplates",
    "create_protocol",
]


class TestDeadSurfaceRemoved:
    """The unused protocol machinery must not creep back."""

    def test_message_types_dead_names_gone(self):
        for name in _DEAD_MESSAGE_TYPES:
            assert not hasattr(message_types_module, name), f"{name} should be removed"

    def test_communication_dead_names_gone(self):
        for name in _DEAD_COMMUNICATION:
            assert not hasattr(communication_module, name), f"{name} should be removed"

    def test_state_has_no_message_processor(self):
        assert not hasattr(state, "message_processor")

    def test_lifespan_wires_no_processing_loop(self):
        src = Path(state.__file__).parent.joinpath("lifespan.py").read_text()
        assert "message_processor" not in src
        assert "start_processing" not in src
        assert "message_processing" not in src


@pytest.fixture
def messaging_app():
    app = FastAPI()
    app.include_router(messages_router.router)
    return app


@pytest.fixture
def send_client(monkeypatch, messaging_app):
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)  # #3445 send-path interface
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=True)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    return TestClient(messaging_app), storage, cm


_VALID_TASK_REQUEST = {
    "task_id": "task-1",
    "service_type": "whisper",
    "payload_ref": "QmTestPayloadRef",
    "max_price": "1.5",
}


class TestSendTaskPayloadValidation:
    """POST /send applies parse_task_payload to task_* envelopes."""

    def test_malformed_task_request_rejected_422(self, send_client):
        client, storage, cm = send_client
        resp = client.post(
            "/api/v1/agent/messages/send",
            json={
                "sender": "buyer-1",
                "recipient": "prov-1",
                "content": {"task_id": "task-1"},  # missing service_type/payload_ref/max_price
                "message_type": "task_request",
                "encrypt": False,
            },
        )
        assert resp.status_code == 422
        storage.store_message.assert_not_called()
        cm.send_personal_message.assert_not_called()

    def test_valid_task_request_accepted(self, send_client):
        client, storage, cm = send_client
        resp = client.post(
            "/api/v1/agent/messages/send",
            json={
                "sender": "buyer-1",
                "recipient": "prov-1",
                "content": _VALID_TASK_REQUEST,
                "message_type": "task_request",
                "encrypt": False,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "success"
        storage.store_message.assert_called_once()

    def test_non_task_type_skips_validation(self, send_client):
        client, storage, cm = send_client
        resp = client.post(
            "/api/v1/agent/messages/send",
            json={
                "sender": "agent-a",
                "recipient": "agent-b",
                "content": {"anything": "goes"},
                "message_type": "direct",
                "encrypt": False,
            },
        )
        assert resp.status_code == 200

    def test_task_payload_is_json_serializable(self):
        """model_dump(mode='json') keeps envelopes JSON-safe end to end."""
        from agent_app.protocols.message_types import create_task_message

        msg = create_task_message("s", "r", "whisper", {"model": "base"}, task_id="t-1")
        json.dumps(msg.to_dict())
        assert msg.payload["priority"] == "normal"
