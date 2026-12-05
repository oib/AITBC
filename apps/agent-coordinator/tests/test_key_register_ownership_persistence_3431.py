"""#3431 pins: key registration ownership, key validation, registry persistence.

Under ``AGENT_MSG_SIGNATURE_MODE=advisory`` any authenticated principal could
make the *first* public-key registration for any ``agent_id`` — the #1846
overwrite guard only fired when a key already existed, and advisory's
log-and-allow scope semantics let the mismatch through. Keys were also stored
unvalidated (the encryptor only accepts PEM RSA) and the whole registry was
in-memory, so every restart re-opened the first-write race for every agent.

Pins:

* advisory: a non-admin principal bound to another agent gets 403 on a
  first-time registration (``key_register_requires_bound_agent_or_admin``);
  the bound agent, an admin, and anonymous-401 semantics are unchanged.
* every mode: non-PEM-RSA payloads (junk, EC keys, sub-2048-bit RSA) get 400.
* ``public_keys.register_public_key`` rejects invalid keys, persists valid
  ones to ``_REGISTRY_PATH`` atomically, rolls the in-memory entry back when
  the persist fails, and ``_load_persisted_registry`` restores entries after
  a simulated restart.
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from agent_app.config import settings
from agent_app.encryption import public_keys
# (helpers/fixtures reused)

from tests import test_phase_c_auth as _tpc  # noqa: F401
from tests.test_phase_c_auth import (  # noqa: F401
    ACCOUNT,
    OTHER_ACCOUNT,
    _admin_headers,
    _register_bound,
    _signed_headers,
)

_PEM_RSA = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
)
_PEM_RSA_1024 = (
    rsa.generate_private_key(public_exponent=65537, key_size=1024)
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
)
_PEM_EC = (
    ec.generate_private_key(ec.SECP256R1())
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
)


def _b64(pem: bytes) -> str:
    return base64.b64encode(pem).decode()


@pytest.fixture
def registry():
    return _tpc.registry.__wrapped__()


@pytest.fixture
def fake_state(registry):
    return _tpc.fake_state.__wrapped__(registry)


@pytest.fixture
def client(monkeypatch, fake_state):
    return _tpc.client.__wrapped__(monkeypatch, fake_state)


@pytest.fixture(autouse=True)
def _clear_key_registry():
    public_keys.PUBLIC_KEY_REGISTRY.clear()
    yield
    public_keys.PUBLIC_KEY_REGISTRY.clear()


@pytest.fixture
def advisory(client, monkeypatch):
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "advisory")
    return client


def _register(
    client,
    agent_id: str,
    headers: dict | None = None,
    public_key: str | None = None,
    signed: tuple | None = None,
):
    body = {"agent_id": agent_id, "public_key": public_key or _b64(_PEM_RSA), "key_id": "k1"}
    if signed is not None:
        headers = _signed_headers(
            signed[0],
            signed[1],
            method="POST",
            path="/api/v1/agent/keys/register",
            body=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        )
    return client.post("/api/v1/agent/keys/register", json=body, headers=headers or {})


class TestFirstWriteOwnership:
    """#3431: advisory can no longer let a foreign principal claim an
    unregistered agent_id — ownership is required for EVERY key write."""

    def test_advisory_other_agent_first_write_403(self, advisory):
        _register_bound(advisory, "agent-1", ACCOUNT)
        _register_bound(advisory, "agent-2", OTHER_ACCOUNT)
        resp = _register(advisory, "agent-1", signed=("agent-2", OTHER_ACCOUNT))
        assert resp.status_code == 403
        assert resp.json()["detail"] == "key_register_requires_bound_agent_or_admin"
        assert "agent-1" not in public_keys.PUBLIC_KEY_REGISTRY

    def test_advisory_bound_agent_first_write_ok(self, advisory):
        _register_bound(advisory, "agent-1", ACCOUNT)
        resp = _register(advisory, "agent-1", signed=("agent-1", ACCOUNT))
        assert resp.status_code == 200, resp.text
        assert "agent-1" in public_keys.PUBLIC_KEY_REGISTRY

    def test_advisory_admin_first_write_ok(self, advisory):
        resp = _register(advisory, "agent-9", _admin_headers())
        assert resp.status_code == 200, resp.text
        assert "agent-9" in public_keys.PUBLIC_KEY_REGISTRY

    def test_advisory_anonymous_first_write_401(self, advisory):
        resp = _register(advisory, "agent-1")
        assert resp.status_code == 401

    def test_enforce_other_agent_first_write_still_403(self, client, monkeypatch):
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        _register_bound(client, "agent-1", ACCOUNT)
        _register_bound(client, "agent-2", OTHER_ACCOUNT)
        resp = _register(client, "agent-1", signed=("agent-2", OTHER_ACCOUNT))
        assert resp.status_code == 403
        assert "agent-1" not in public_keys.PUBLIC_KEY_REGISTRY


class TestKeyValidation:
    """#3431: only PEM RSA >=2048 is storable — the shape MessageEncryptor
    actually consumes."""

    @pytest.mark.parametrize(
        "public_key",
        [
            _b64(b"this is not a pem key"),
            _b64(_PEM_EC),
            _b64(_PEM_RSA_1024),
            base64.b64encode(b"\x00" * 32).decode(),
        ],
        ids=["junk", "ec-key", "rsa-1024", "zeros"],
    )
    def test_invalid_key_400(self, advisory, public_key):
        _register_bound(advisory, "agent-1", ACCOUNT)
        resp = _register(advisory, "agent-1", signed=("agent-1", ACCOUNT), public_key=public_key)
        assert resp.status_code == 400, resp.text
        assert "agent-1" not in public_keys.PUBLIC_KEY_REGISTRY

    def test_valid_key_200(self, advisory):
        _register_bound(advisory, "agent-1", ACCOUNT)
        resp = _register(advisory, "agent-1", signed=("agent-1", ACCOUNT))
        assert resp.status_code == 200, resp.text


class TestRegistryPersistence:
    def test_register_persists_and_reloads(self, monkeypatch, tmp_path):
        registry_path = tmp_path / "agent_public_keys.json"
        monkeypatch.setattr(public_keys, "_REGISTRY_PATH", registry_path)
        public_keys.PUBLIC_KEY_REGISTRY.clear()

        assert public_keys.register_public_key("agent-p", _PEM_RSA, "k-1", identity_address="0xabc") is True
        assert registry_path.exists()
        stored = json.loads(registry_path.read_text())
        assert stored["agent-p"]["key_id"] == "k-1"
        assert stored["agent-p"]["identity_address"] == "0xabc"
        assert base64.b64decode(stored["agent-p"]["public_key"]) == _PEM_RSA

        # Simulated restart: empty in-memory dict, reload from disk.
        public_keys.PUBLIC_KEY_REGISTRY.clear()
        public_keys._load_persisted_registry()
        assert public_keys.get_public_key("agent-p") == _PEM_RSA
        entry = public_keys.PUBLIC_KEY_REGISTRY["agent-p"]
        assert entry["key_id"] == "k-1"
        assert entry["identity_address"] == "0xabc"

    def test_invalid_key_rejected_not_persisted(self, monkeypatch, tmp_path):
        registry_path = tmp_path / "agent_public_keys.json"
        monkeypatch.setattr(public_keys, "_REGISTRY_PATH", registry_path)
        public_keys.PUBLIC_KEY_REGISTRY.clear()

        assert public_keys.register_public_key("agent-bad", b"not-a-key") is False
        assert "agent-bad" not in public_keys.PUBLIC_KEY_REGISTRY
        assert not registry_path.exists()

    def test_persist_failure_rolls_back(self, monkeypatch, tmp_path):
        # _REGISTRY_PATH.parent must exist but the file path must be
        # unwritable: point it inside a regular file so open() fails.
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        monkeypatch.setattr(public_keys, "_REGISTRY_PATH", blocker / "keys.json")
        public_keys.PUBLIC_KEY_REGISTRY.clear()

        assert public_keys.register_public_key("agent-rb", _PEM_RSA) is False
        assert "agent-rb" not in public_keys.PUBLIC_KEY_REGISTRY

    def test_overwrite_restores_prior_on_persist_failure(self, monkeypatch, tmp_path):
        registry_path = tmp_path / "agent_public_keys.json"
        monkeypatch.setattr(public_keys, "_REGISTRY_PATH", registry_path)
        public_keys.PUBLIC_KEY_REGISTRY.clear()
        assert public_keys.register_public_key("agent-r", _PEM_RSA, "first") is True

        blocker = tmp_path / "blocker2"
        blocker.write_text("x")
        monkeypatch.setattr(public_keys, "_REGISTRY_PATH", blocker / "keys.json")
        other_pem = (
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
            .public_key()
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        )
        assert public_keys.register_public_key("agent-r", other_pem, "second") is False
        # The prior registration survives the failed overwrite.
        assert public_keys.PUBLIC_KEY_REGISTRY["agent-r"]["key_id"] == "first"
        assert public_keys.get_public_key("agent-r") == _PEM_RSA
