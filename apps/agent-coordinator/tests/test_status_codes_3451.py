"""#3451: messaging must answer 4xx/503/ surfaced errors — not 500-for-client-state
or 200-with-empty-list-for-backend-failure.

Pins:
- ``POST /send`` with ``encrypt=true`` maps a missing recipient public key or
  missing sender signing key to 422 (was 500 "Failed to encrypt message").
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


class TestSendEncryptionClientState:
    """Missing keys are caller state → 422, not 500."""

    def test_missing_recipient_key_is_422(self, client, monkeypatch):
        encryptor = MagicMock()
        encryptor.get_public_key.return_value = None
        encryptor.encrypt_message.return_value = None
        monkeypatch.setattr(messages_router, "get_encryptor", lambda: encryptor)

        response = client.post("/api/v1/agent/messages/send", json=_send_payload())

        assert response.status_code == 422
        assert "public key" in response.json()["detail"]

    def test_missing_sender_signing_key_is_422(self, client, monkeypatch):
        encryptor = MagicMock()
        encryptor.get_public_key.return_value = b"pem"
        encryptor.has_private_key.return_value = False
        encryptor.encrypt_message.return_value = None
        monkeypatch.setattr(messages_router, "get_encryptor", lambda: encryptor)

        response = client.post("/api/v1/agent/messages/send", json=_send_payload())

        assert response.status_code == 422
        assert "signing key" in response.json()["detail"]

    def test_encrypt_with_keys_still_succeeds(self, client, monkeypatch):
        from agent_app.encryption import EncryptedMessage

        encryptor = MagicMock()
        encryptor.get_public_key.return_value = b"pem"
        encryptor.has_private_key.return_value = True
        encryptor.encrypt_message.return_value = EncryptedMessage(
            ciphertext=b"c", session_key=b"s", nonce=b"n", signature=b"sig", sender_id="agent-a"
        )
        monkeypatch.setattr(messages_router, "get_encryptor", lambda: encryptor)

        response = client.post("/api/v1/agent/messages/send", json=_send_payload())

        assert response.status_code == 200
        assert response.json()["status"] == "success"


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
