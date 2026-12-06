"""CRYPTO-MSG-SIG-REPLAY-1 (#4300): freshness-bound signatures + replay cache.

Residual of #1551: the RSA-PSS signature covered ``ciphertext`` only, so a
genuine captured ``EncryptedMessage`` replayed verbatim — or with swapped
``sender_id``/``timestamp``/``nonce`` — still verified and decrypted. The
signed preimage now binds all four fields, ``decrypt_message`` enforces a
freshness window, and a bounded seen-(sender, recipient, nonce) cache
rejects verbatim replays within the window.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from agent_app.encryption.message_encryption import (
    MESSAGE_FRESHNESS_SECONDS,
    MessageEncryptor,
    _signature_payload,
)


@pytest.fixture
def encryptor(tmp_path) -> MessageEncryptor:
    enc = MessageEncryptor(keys_dir=str(tmp_path / "keys"))
    enc.generate_key_pair("alice")
    enc.generate_key_pair("bob")
    enc.generate_key_pair("carol")
    return enc


def _signed_copy(encryptor: MessageEncryptor, msg, **overrides):
    """Re-sign a message variant with alice's key — produces blobs whose
    signature is genuinely valid for the tampered fields."""
    fields = {
        "sender_id": msg.sender_id,
        "timestamp": msg.timestamp,
        "nonce": msg.nonce,
        "ciphertext": msg.ciphertext,
    }
    fields.update(overrides)
    pair = encryptor.key_pairs[msg.sender_id]
    private_key = serialization.load_pem_private_key(pair.private_key, password=None)
    signature = private_key.sign(
        _signature_payload(fields["sender_id"], fields["timestamp"], fields["nonce"], fields["ciphertext"]),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
        hashes.SHA256(),
    )
    return dataclasses.replace(
        msg,
        signature=signature,
        sender_id=fields["sender_id"],
        timestamp=fields["timestamp"],
        nonce=fields["nonce"],
        ciphertext=fields["ciphertext"],
    )


def test_fresh_roundtrip_still_decrypts(encryptor: MessageEncryptor) -> None:
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    assert encryptor.decrypt_message(msg, "bob") == {"text": "hello"}


def test_tampered_timestamp_fails(encryptor: MessageEncryptor) -> None:
    """Pre-fix the timestamp was unsigned — an attacker could freshen a stale
    blob. Now any timestamp swap breaks the signature."""
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    forged = dataclasses.replace(msg, timestamp=datetime.now(UTC) + timedelta(seconds=1))
    assert encryptor.decrypt_message(forged, "bob") is None
    assert encryptor.verify_signature(forged, "alice") is False


def test_tampered_nonce_fails(encryptor: MessageEncryptor) -> None:
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    forged = dataclasses.replace(msg, nonce=b"\x11" * 12)
    assert encryptor.decrypt_message(forged, "bob") is None


def test_sender_swap_to_registered_agent_fails(encryptor: MessageEncryptor) -> None:
    """Rebinding sender_id to another *registered* agent must not verify —
    the preimage binds the claimed sender."""
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    forged = dataclasses.replace(msg, sender_id="carol")
    assert encryptor.decrypt_message(forged, "bob") is None


def test_stale_timestamp_rejected_even_with_valid_signature(encryptor: MessageEncryptor) -> None:
    """A genuinely-signed but old blob (captured and replayed later) dies on
    the freshness window — signature alone no longer suffices."""
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    stale = _signed_copy(encryptor, msg, timestamp=datetime.now(UTC) - timedelta(seconds=MESSAGE_FRESHNESS_SECONDS + 60))
    assert encryptor.decrypt_message(stale, "bob") is None
    # verify_signature stays a pure crypto check — freshness/replay are
    # decrypt-time acceptance policy, not signature validity.
    assert encryptor.verify_signature(stale, "alice") is True


def test_future_dated_timestamp_rejected(encryptor: MessageEncryptor) -> None:
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    future = _signed_copy(encryptor, msg, timestamp=datetime.now(UTC) + timedelta(seconds=MESSAGE_FRESHNESS_SECONDS + 60))
    assert encryptor.decrypt_message(future, "bob") is None


def test_verbatim_replay_rejected(encryptor: MessageEncryptor) -> None:
    """The headline residual: the identical blob submitted twice decrypts
    once, then is rejected by the seen-nonce cache."""
    msg = encryptor.encrypt_message({"text": "hello"}, "alice", "bob")
    assert msg is not None
    assert encryptor.decrypt_message(msg, "bob") == {"text": "hello"}
    assert encryptor.decrypt_message(msg, "bob") is None


def test_distinct_messages_with_same_sender_not_blocked(encryptor: MessageEncryptor) -> None:
    """The replay key is per-message (nonce), not per-sender — a second
    genuine message from alice still decrypts after the first was consumed."""
    first = encryptor.encrypt_message({"text": "one"}, "alice", "bob")
    second = encryptor.encrypt_message({"text": "two"}, "alice", "bob")
    assert first is not None and second is not None
    assert encryptor.decrypt_message(first, "bob") == {"text": "one"}
    assert encryptor.decrypt_message(second, "bob") == {"text": "two"}
