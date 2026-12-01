"""#3451: messaging must answer 4xx/503/ surfaced errors — not 500-for-client-state
or 200-with-empty-list-for-backend-failure.

Pins:
- ``POST /send`` with ``encrypt=true`` answers 422 — coordinator-side message
  encryption was removed in #3429 (the #3451 missing-key 422s collapsed into
  a single "not supported" rejection before any key lookup).
- ``GET /inbox`` and the ``GET /{agent_id}`` compatibility route answer 503
  when message storage is absent (was 200 with an empty list).
- ``POST /subscribe``/``/unsubscribe`` and ``GET /subscriptions/{agent}``
  answer 503 when the Redis subscription backend is unavailable (was 500),
  and ``MessageStorage.get_subscriptions`` surfaces Redis failures instead of
  returning ``[]``.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from agent_app.routers import messages as messages_router
from agent_app.storage import message_storage as storage_mod

# On the unfixed tree StorageUnavailableError does not exist; fall back to
# RuntimeError so the pins still *run* unfixed and fail on the status code.
StorageUnavailableError = getattr(storage_mod, "StorageUnavailableError", RuntimeError)


@pytest.fixture
def messaging_app():
    app = FastAPI()
    app.include_router(messages_router.router)
    return app


@pytest.fixture
def fake_storage():
    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)  # #3445 send-path interface
    storage.add_subscription = AsyncMock(return_value=True)
    storage.remove_subscription = AsyncMock(return_value=True)
    storage.get_subscriptions = AsyncMock(return_value=[])
    return storage


@pytest.fixture
def client(monkeypatch, messaging_app, fake_storage):
    from agent_app.config import settings

    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=fake_storage))
    monkeypatch.setattr(
        messages_router,
        "get_connection_manager",
        lambda: MagicMock(send_personal_message=AsyncMock(return_value=True)),
    )
    return TestClient(messaging_app)


def _send_payload(**overrides):
    payload = {
        "sender": "agent-a",
        "recipient": "agent-b",
        "content": {"text": "hello"},
        "message_type": "direct",
        "encrypt": True,
        "priority": "normal",
    }
    payload.update(overrides)
    return payload


class TestSendEncryptionRemoved:
    """#3429: ``encrypt=true`` is rejected — coordinator-side "end-to-end"
    encryption was dead (no production path creates sender key pairs) and
    the option is removed rather than silently sending plaintext."""

    def test_encrypt_true_is_422_not_supported(self, client):
        response = client.post("/api/v1/agent/messages/send", json=_send_payload())

        assert response.status_code == 422
        assert "not supported" in response.json()["detail"]

    def test_encrypt_true_rejected_before_idempotent_replay(self, client, fake_storage):
        """A replayed ``message_id`` must not smuggle ``encrypt=true`` through
        the idempotency path as a 200."""
        fake_storage.get_message = AsyncMock(return_value={"sender": "agent-a", "recipient": "agent-b", "status": "delivered"})
        response = client.post(
            "/api/v1/agent/messages/send",
            json=_send_payload(message_id="msg_existing_1"),
        )

        assert response.status_code == 422
        assert "not supported" in response.json()["detail"]

    def test_unencrypted_send_still_works(self, client):
        response = client.post("/api/v1/agent/messages/send", json=_send_payload(encrypt=False))

        assert response.status_code == 200
        assert response.json()["encrypted"] is False


class TestAbsentStorageIs503:
    """Absent storage is an outage — never a 200 empty list."""

    def test_inbox_without_storage_is_503(self, client, monkeypatch):
        monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=None))
        response = client.get("/api/v1/agent/messages/inbox", params={"agent_id": "agent-a"})
        assert response.status_code == 503

    def test_agent_compat_route_without_storage_is_503(self, client, monkeypatch):
        monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=None))
        response = client.get("/api/v1/agent/messages/agent-a")
        assert response.status_code == 503

    def test_history_without_storage_still_503(self, client, monkeypatch):
        monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=None))
        response = client.get("/api/v1/agent/messages/history")
        assert response.status_code == 503


class TestSubscriptionBackendUnavailable:
    """Redis subscription backend down → 503, surfaced errors not []."""

    def test_subscribe_backend_down_is_503(self, client, fake_storage):
        fake_storage.add_subscription = AsyncMock(side_effect=StorageUnavailableError("Redis not connected"))
        response = client.post("/api/v1/agent/messages/subscribe", json={"agent_id": "agent-a", "topic": "jobs"})
        assert response.status_code == 503

    def test_unsubscribe_backend_down_is_503(self, client, fake_storage):
        fake_storage.remove_subscription = AsyncMock(side_effect=StorageUnavailableError("Redis not connected"))
        response = client.post("/api/v1/agent/messages/unsubscribe", json={"agent_id": "agent-a", "topic": "jobs"})
        assert response.status_code == 503

    def test_get_subscriptions_backend_down_is_503(self, client, fake_storage):
        fake_storage.get_subscriptions = AsyncMock(side_effect=StorageUnavailableError("subscription backend unavailable"))
        response = client.get("/api/v1/agent/messages/subscriptions/agent-a")
        assert response.status_code == 503

    def test_storage_raises_unavailable_when_redis_disconnected(self):
        storage = storage_mod.MessageStorage(redis_url="redis://localhost:6379/1")
        storage.redis = None
        with pytest.raises(StorageUnavailableError):
            asyncio.run(storage.add_subscription("agent-a", "jobs"))

    def test_get_subscriptions_surfaces_redis_failure(self):
        storage = storage_mod.MessageStorage(redis_url="redis://localhost:6379/1")
        storage.redis = AsyncMock()
        storage.redis.smembers.side_effect = RedisError("connection refused")
        with pytest.raises(StorageUnavailableError):
            asyncio.run(storage.get_subscriptions("agent-a"))

    def test_get_topic_subscribers_surfaces_redis_failure(self):
        storage = storage_mod.MessageStorage(redis_url="redis://localhost:6379/1")
        storage.redis = AsyncMock()
        storage.redis.smembers.side_effect = RedisError("connection refused")
        with pytest.raises(StorageUnavailableError):
            asyncio.run(storage.get_topic_subscribers("jobs"))
