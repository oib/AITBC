"""#3429 pins: AUDIT-AC-AUTH-MESSAGE-ENCRYPTION-DEAD-1.

Coordinator-side "end-to-end" message encryption is dead — no production
path creates sender key pairs, so ``encrypt=true`` could only ever fail
(and defaulted to True, 422ing ordinary sends). The option is removed:
``encrypt=true`` answers 422 before signature checks or the idempotency
lookup, and ``_load_keys`` no longer loads ``_old_`` rotation backups.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_app.encryption.message_encryption import AgentKeyPair, MessageEncryptor, get_encryptor
from agent_app.routers import messages as messages_router


@pytest.fixture
def messaging_app():
    app = FastAPI()
    app.include_router(messages_router.router)
    return app


@pytest.fixture
def client(monkeypatch, messaging_app):
    from agent_app.config import settings

    storage = MagicMock()
    storage.store_message = AsyncMock(return_value=True)
    storage.get_message = AsyncMock(return_value=None)
    storage.update_message_status = AsyncMock(return_value=True)
    storage.mark_message_delivered = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.send_personal_message = AsyncMock(return_value=True)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(messages_router, "state", MagicMock(message_storage=storage))
    monkeypatch.setattr(messages_router, "get_connection_manager", lambda: cm)
    return TestClient(messaging_app)


def _payload(**overrides):
    payload = {
        "sender": "enc3429-sender",
        "recipient": "enc3429-recipient",
        "content": {"text": "hello"},
        "message_type": "direct",
        "priority": "normal",
    }
    payload.update(overrides)
    return payload


class TestEncryptOptionRemoved:
    def test_encrypt_true_is_422_even_with_working_keys(self, client):
        """With sender AND recipient keys fully provisioned the unfixed tree
        returned 200 — the option is dead, so it must 422 regardless."""
        encryptor = get_encryptor()
        encryptor.generate_key_pair("enc3429-sender")
        encryptor.generate_key_pair("enc3429-recipient")

        response = client.post("/api/v1/agent/messages/send", json=_payload(encrypt=True))

        assert response.status_code == 422
        assert "not supported" in response.json()["detail"]

    def test_encrypt_omitted_sends_unencrypted(self, client):
        """Unfixed default was encrypt=True → 422 on missing keys; the field
        now defaults False and plain sends work."""
        response = client.post(
            "/api/v1/agent/messages/send",
            json=_payload(sender="enc3429-plain-a", recipient="enc3429-plain-b"),
        )

        assert response.status_code == 200
        assert response.json()["encrypted"] is False

    def test_encrypt_false_sends_unencrypted(self, client):
        response = client.post(
            "/api/v1/agent/messages/send",
            json=_payload(sender="enc3429-plain-c", recipient="enc3429-plain-d", encrypt=False),
        )

        assert response.status_code == 200
        assert response.json()["encrypted"] is False


class TestLoadKeysSkipsRotationBackups:
    """``_load_keys``' ``_old_`` filter was a no-op — ``{agent}_old_{key_id}.json``
    backups never end with ``_old_``, so a rotated-out private key could win
    the ``key_pairs`` slot over the current key."""

    @staticmethod
    def _write_key(dirpath, filename, agent_id, key_id):
        pair = AgentKeyPair(
            agent_id=agent_id,
            public_key=b"pub",
            private_key=b"priv",
            key_id=key_id,
        )
        (dirpath / filename).write_text(json.dumps(pair.to_dict()), encoding="utf-8")

    def test_backup_only_file_loads_nothing(self, tmp_path):
        self._write_key(
            tmp_path,
            "agent-x_old_agent-x_20240101000000.json",
            "agent-x",
            "agent-x_20230101000000",
        )

        encryptor = MessageEncryptor(keys_dir=str(tmp_path))

        assert "agent-x" not in encryptor.key_pairs

    def test_current_key_wins_over_backup(self, tmp_path):
        self._write_key(tmp_path, "agent-y.json", "agent-y", "agent-y_CURRENT")
        self._write_key(
            tmp_path,
            "agent-y_old_agent-y_20240101000000.json",
            "agent-y",
            "agent-y_20230101000000",
        )

        encryptor = MessageEncryptor(keys_dir=str(tmp_path))

        assert encryptor.key_pairs["agent-y"].key_id == "agent-y_CURRENT"

    def test_agent_id_containing_old_still_loads(self, tmp_path):
        self._write_key(tmp_path, "my_old_agent.json", "my_old_agent", "k1")

        encryptor = MessageEncryptor(keys_dir=str(tmp_path))

        assert "my_old_agent" in encryptor.key_pairs
