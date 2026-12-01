"""#3440 pins: max_message_size is enforced on /send content and /subscribe filter.

The configured 1 MB ``max_message_size`` was never enforced — ``/send``
``content`` and ``SubscribeRequest.filter`` were unbounded up to the 5 MB
body cap, so any registered agent could park ~5 MB per message in Redis
for 7 days at 50 requests/min. Oversized serialized payloads now get 413
before any storage or signature work.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.config import settings
from agent_app.routers import messages as messages_router


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(messages_router.router)
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.add_subscription = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=False)
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    return TestClient(app), storage


def _send_payload(content: dict) -> dict:
    return {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": content,
        "message_type": "direct",
        "encrypt": False,
    }


def test_send_rejects_oversized_content(client):
    c, storage = client
    big = {"blob": "x" * (settings.max_message_size + 1)}
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload(big))
    assert resp.status_code == 413
    assert "max_message_size" in resp.json()["detail"]
    storage.store_message.assert_not_called()


def test_send_accepts_content_at_limit(client):
    c, storage = client
    # Serialized content just under the cap passes; the 5 MB body cap is
    # not what we are testing here.
    content = {"blob": "x" * (settings.max_message_size - 64)}
    resp = c.post("/api/v1/agent/messages/send", json=_send_payload(content))
    assert resp.status_code == 200
    storage.store_message.assert_called_once()


def test_subscribe_rejects_oversized_filter(client):
    c, storage = client
    resp = c.post(
        "/api/v1/agent/messages/subscribe",
        json={"agent_id": "agent-a", "topic": "t", "filter": {"blob": "x" * (settings.max_message_size + 1)}},
    )
    assert resp.status_code == 413
    storage.add_subscription.assert_not_called()


def test_subscribe_accepts_small_filter(client):
    c, storage = client
    resp = c.post(
        "/api/v1/agent/messages/subscribe",
        json={"agent_id": "agent-a", "topic": "t", "filter": {"kind": "task"}},
    )
    assert resp.status_code == 200
    storage.add_subscription.assert_called_once()
