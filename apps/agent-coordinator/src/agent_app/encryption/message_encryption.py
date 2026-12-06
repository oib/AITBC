"""
Message Encryption Module for AITBC Agent Coordinator
Implements end-to-end message encryption using agent public/private keys
"""

import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey

from aitbc.aitbc_logging import get_logger

from . import public_keys

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    InvalidSignature,
    InvalidTag,
    UnsupportedAlgorithm,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)

# CRYPTO-MSG-SIG-REPLAY-1 (#4300, residual of #1551): the signature must bind
# every security-relevant field, not just the ciphertext — previously a
# captured blob replayed verbatim (or with swapped sender_id/timestamp/nonce)
# still verified. The signed preimage now covers sender_id, timestamp, nonce
# and ciphertext; decrypt_message additionally enforces a freshness window
# and a bounded seen-(sender, recipient, nonce) cache. The encrypt option was
# removed in #3429 so this module is dormant — the binding hardens it for any
# revival rather than gating a live rollout.
MESSAGE_FRESHNESS_SECONDS = 300.0
_SEEN_MESSAGE_LIMIT = 4096
_SIGNATURE_DOMAIN = b"aitbc-msgsig-v1"


def _signature_payload(sender_id: str, timestamp: datetime, nonce: bytes, ciphertext: bytes) -> bytes:
    """Canonical bytes the RSA-PSS signature covers."""
    return b"\x00".join(
        [
            _SIGNATURE_DOMAIN,
            sender_id.encode("utf-8"),
            timestamp.isoformat().encode("utf-8"),
            nonce,
            ciphertext,
        ]
    )


def _message_age_seconds(timestamp: datetime) -> float:
    """Age of a message timestamp in seconds; naive values are treated as UTC."""
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return (datetime.now(UTC) - timestamp).total_seconds()


@dataclass
class EncryptedMessage:
    """Encrypted message structure"""

    ciphertext: bytes
    session_key: bytes
    nonce: bytes
    signature: bytes
    sender_id: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for transmission"""
        import base64

        return {
            "ciphertext": base64.b64encode(self.ciphertext).decode("utf-8"),
            "session_key": base64.b64encode(self.session_key).decode("utf-8"),
            "nonce": base64.b64encode(self.nonce).decode("utf-8"),
            "signature": base64.b64encode(self.signature).decode("utf-8"),
            "sender_id": self.sender_id,
            "timestamp": self.timestamp.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EncryptedMessage":
        """Create from dictionary"""
        import base64

        return cls(
            ciphertext=base64.b64decode(data["ciphertext"]),
            session_key=base64.b64decode(data["session_key"]),
            nonce=base64.b64decode(data["nonce"]),
            signature=base64.b64decode(data["signature"]),
            sender_id=data["sender_id"],
            timestamp=datetime.fromisoformat(data["timestamp"]),
        )


@dataclass
class AgentKeyPair:
    """Agent key pair for encryption"""

    agent_id: str
    public_key: bytes
    private_key: bytes | None = None
    key_id: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        import base64

        result = {
            "agent_id": self.agent_id,
            "public_key": base64.b64encode(self.public_key).decode("utf-8"),
            "key_id": self.key_id,
            "created_at": self.created_at.isoformat(),
        }
        if self.private_key:
            result["private_key"] = base64.b64encode(self.private_key).decode("utf-8")
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentKeyPair":
        """Create from dictionary"""
        import base64

        return cls(
            agent_id=data["agent_id"],
            public_key=base64.b64decode(data["public_key"]),
            private_key=base64.b64decode(data["private_key"]) if data.get("private_key") else None,
            key_id=data.get("key_id", ""),
            created_at=datetime.fromisoformat(data["created_at"]),
        )


class MessageEncryptor:
    """Message encryption and decryption handler"""

    def __init__(self, keys_dir: str | None = None) -> None:
        if keys_dir is None:
            # Late-bound: DATA_DIR follows AITBC_DATA_DIR, which test harnesses
            # redirect — a literal /var/lib/aitbc default would ignore that.
            from aitbc.constants import DATA_DIR

            keys_dir = str(DATA_DIR / "agent_keys")
        self.keys_dir = keys_dir
        self.key_pairs: dict[str, AgentKeyPair] = {}
        # (sender_id, recipient_id, nonce) -> expiry epoch; populated only
        # after a signature verifies, so unauthenticated blobs cannot poison it.
        self._seen_messages: OrderedDict[tuple[str, str, bytes], float] = OrderedDict()
        os.makedirs(keys_dir, mode=448, exist_ok=True)
        self._load_keys()

    def generate_key_pair(self, agent_id: str) -> AgentKeyPair:
        """Generate RSA key pair for an agent"""
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048, backend=default_backend())
        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
        )
        private_key_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        key_id = f"{agent_id}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
        key_pair = AgentKeyPair(agent_id=agent_id, public_key=public_key, private_key=private_key_bytes, key_id=key_id)
        self.key_pairs[agent_id] = key_pair
        public_keys.register_public_key(agent_id, public_key, key_id)
        self._save_key_pair(key_pair)
        logger.info("Generated key pair for agent %s", agent_id)
        return key_pair

    def get_public_key(self, agent_id: str) -> bytes | None:
        """Get public key for an agent.

        First checks locally known key pairs, then the runtime public key
        registry that is populated by the key exchange HTTP endpoints.
        """
        if agent_id in self.key_pairs:
            return self.key_pairs[agent_id].public_key
        return public_keys.get_public_key(agent_id)

    def has_private_key(self, agent_id: str) -> bool:
        """True when this encryptor holds a private key that can sign as ``agent_id``."""
        pair = self.key_pairs.get(agent_id)
        return pair is not None and bool(pair.private_key)

    def register_public_key(self, agent_id: str, public_key: bytes) -> bool:
        """Register a public key for an agent (from other agents)"""
        key_id = f"{agent_id}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
        key_pair = AgentKeyPair(agent_id=agent_id, public_key=public_key, private_key=None, key_id=key_id)
        self.key_pairs[agent_id] = key_pair
        public_keys.register_public_key(agent_id, public_key, key_id)
        logger.info("Registered public key for agent %s", agent_id)
        return True

    def encrypt_message(self, message: dict[str, Any], sender_id: str, recipient_id: str) -> EncryptedMessage | None:
        """Encrypt a message for a recipient"""
        try:
            recipient_public_key = self.get_public_key(recipient_id)
            if not recipient_public_key:
                logger.error("No public key for recipient %s", recipient_id)
                return None
            message_json = json.dumps(message).encode("utf-8")
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            session_key = os.urandom(32)
            aesgcm = AESGCM(session_key)
            nonce = os.urandom(12)
            ciphertext = aesgcm.encrypt(nonce, message_json, None)
            recipient_key = serialization.load_pem_public_key(recipient_public_key, backend=default_backend())
            if not isinstance(recipient_key, RSAPublicKey):
                raise TypeError(f"Encryption only supported for RSA keys, got {type(recipient_key)}")
            encrypted_session_key = recipient_key.encrypt(
                session_key, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
            )
            if sender_id not in self.key_pairs or not self.key_pairs[sender_id].private_key:
                logger.error("No private key for sender %s", sender_id)
                return None
            sender_private_key_bytes = self.key_pairs[sender_id].private_key
            if sender_private_key_bytes is None:
                logger.error("No private key for sender %s", sender_id)
                return None
            sender_private_key = serialization.load_pem_private_key(
                sender_private_key_bytes, password=None, backend=default_backend()
            )
            if not isinstance(sender_private_key, RSAPrivateKey):
                raise TypeError(f"Signing only supported for RSA keys, got {type(sender_private_key)}")
            timestamp = datetime.now(UTC)
            signature = sender_private_key.sign(
                _signature_payload(sender_id, timestamp, nonce, ciphertext),
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
                hashes.SHA256(),
            )
            encrypted_msg = EncryptedMessage(
                ciphertext=ciphertext,
                session_key=encrypted_session_key,
                nonce=nonce,
                signature=signature,
                sender_id=sender_id,
                timestamp=timestamp,
            )
            logger.info("Encrypted message from %s to %s", sender_id, recipient_id)
            return encrypted_msg
        except _OPS_ERRORS as e:
            logger.error("Error encrypting message: %s", e)
            return None

    def decrypt_message(self, encrypted_msg: EncryptedMessage, recipient_id: str) -> dict[str, Any] | None:
        """Decrypt a message"""
        try:
            if recipient_id not in self.key_pairs or not self.key_pairs[recipient_id].private_key:
                logger.error("No private key for recipient %s", recipient_id)
                return None
            recipient_private_key_bytes = self.key_pairs[recipient_id].private_key
            if recipient_private_key_bytes is None:
                logger.error("No private key for recipient %s", recipient_id)
                return None
            # #4300: freshness is checked before the expensive RSA/AES work.
            # The timestamp is inside the signed preimage, so an attacker
            # cannot freshen a replayed blob — only the original sender's
            # clock decides.
            if not self._timestamp_fresh(encrypted_msg):
                return None
            recipient_private_key = serialization.load_pem_private_key(
                recipient_private_key_bytes, password=None, backend=default_backend()
            )
            if not isinstance(recipient_private_key, RSAPrivateKey):
                raise TypeError(f"Decryption only supported for RSA keys, got {type(recipient_private_key)}")
            session_key = recipient_private_key.decrypt(
                encrypted_msg.session_key,
                padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
            )
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            aesgcm = AESGCM(session_key)
            message_json = aesgcm.decrypt(encrypted_msg.nonce, encrypted_msg.ciphertext, None)
            # CRYPTO-AUDIT-1 (#1551): fail closed — a message whose claimed
            # sender_id has no registered public key, or whose signature does
            # not verify, must not yield plaintext. Previously an unknown
            # sender skipped verification entirely and still decrypted.
            sender_public_key_bytes = self.get_public_key(encrypted_msg.sender_id)
            if not sender_public_key_bytes:
                logger.warning("Rejecting message from %s: no registered public key", encrypted_msg.sender_id)
                return None
            sender_public_key = serialization.load_pem_public_key(sender_public_key_bytes, backend=default_backend())
            if not isinstance(sender_public_key, RSAPublicKey):
                raise TypeError(f"Signature verification only supported for RSA keys, got {type(sender_public_key)}")
            try:
                sender_public_key.verify(
                    encrypted_msg.signature,
                    _signature_payload(
                        encrypted_msg.sender_id, encrypted_msg.timestamp, encrypted_msg.nonce, encrypted_msg.ciphertext
                    ),
                    padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
                    hashes.SHA256(),
                )
                logger.info("Signature verified for message from %s", encrypted_msg.sender_id)
            except InvalidSignature as e:
                logger.warning("Signature verification failed: %s", e)
                return None
            # #4300: replay guard — call only after the signature verifies so
            # unauthenticated blobs cannot poison the cache.
            if self._is_replay(encrypted_msg.sender_id, recipient_id, encrypted_msg.nonce):
                return None
            message: dict[str, Any] = json.loads(message_json.decode("utf-8"))
            logger.info("Decrypted message from %s to %s", encrypted_msg.sender_id, recipient_id)
            return message
        except _OPS_ERRORS as e:
            logger.error("Error decrypting message: %s", e)
            return None

    def verify_signature(self, encrypted_msg: EncryptedMessage, sender_id: str) -> bool:
        """Verify message signature without decrypting"""
        try:
            sender_public_key_bytes = self.get_public_key(sender_id)
            if not sender_public_key_bytes:
                logger.error("No public key for sender %s", sender_id)
                return False
            sender_public_key = serialization.load_pem_public_key(sender_public_key_bytes, backend=default_backend())
            if not isinstance(sender_public_key, RSAPublicKey):
                raise TypeError(f"Signature verification only supported for RSA keys, got {type(sender_public_key)}")
            sender_public_key.verify(
                encrypted_msg.signature,
                _signature_payload(
                    encrypted_msg.sender_id, encrypted_msg.timestamp, encrypted_msg.nonce, encrypted_msg.ciphertext
                ),
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
                hashes.SHA256(),
            )
            logger.info("Signature verified for message from %s", sender_id)
            return True
        except _OPS_ERRORS as e:
            logger.warning("Signature verification failed: %s", e)
            return False

    def _timestamp_fresh(self, encrypted_msg: EncryptedMessage) -> bool:
        """#4300: reject stale/future-dated blobs before the RSA/AES work."""
        if abs(_message_age_seconds(encrypted_msg.timestamp)) > MESSAGE_FRESHNESS_SECONDS:
            logger.warning("Rejecting stale or future-dated message from %s", encrypted_msg.sender_id)
            return False
        return True

    def _is_replay(self, sender_id: str, recipient_id: str, nonce: bytes) -> bool:
        """#4300: seen-(sender, recipient, nonce) check; records on first sight.

        Entries live for the freshness window; the cache is per-process, so a
        restart re-opens replay only for blobs still inside the window.
        """
        now = time.time()
        replay_key = (sender_id, recipient_id, nonce)
        seen_expiry = self._seen_messages.get(replay_key)
        if seen_expiry is not None and seen_expiry > now:
            logger.warning("Rejecting replayed message from %s", sender_id)
            return True
        if len(self._seen_messages) >= _SEEN_MESSAGE_LIMIT:
            self._evict_seen_messages(now)
        self._seen_messages[replay_key] = now + MESSAGE_FRESHNESS_SECONDS
        self._seen_messages.move_to_end(replay_key)
        return False

    def _evict_seen_messages(self, now: float) -> None:
        """Drop expired replay-cache entries, then oldest-first overflow."""
        expired = [key for key, expiry in self._seen_messages.items() if expiry <= now]
        for key in expired:
            del self._seen_messages[key]
        while len(self._seen_messages) >= _SEEN_MESSAGE_LIMIT:
            self._seen_messages.popitem(last=False)

    def rotate_key_pair(self, agent_id: str) -> AgentKeyPair | None:
        """Rotate key pair for an agent"""
        if agent_id in self.key_pairs:
            old_key = self.key_pairs[agent_id]
            backup_path = os.path.join(self.keys_dir, f"{agent_id}_old_{old_key.key_id}.json")
            # The backup holds the old private key — same 0o600-at-creation
            # rule as _save_key_pair (write-then-chmod leaves a umask window).
            fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)  # tighten pre-existing loose files
            with os.fdopen(fd, "w") as f:
                json.dump(old_key.to_dict(), f, indent=2)
            new_key = self.generate_key_pair(agent_id)
            logger.info("Rotated key pair for agent %s", agent_id)
            return new_key
        return None

    def _save_key_pair(self, key_pair: AgentKeyPair) -> None:
        """Save key pair to disk"""
        key_path = os.path.join(self.keys_dir, f"{key_pair.agent_id}.json")
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)  # tighten pre-existing loose files
        with os.fdopen(fd, "w") as f:
            json.dump(key_pair.to_dict(), f, indent=2)

    def _load_keys(self) -> None:
        """Load key pairs from disk"""
        # #3429: rotation backups are named ``{agent}_old_{key_id}.json``
        # where key_id ends in a 14-digit timestamp — the old
        # ``endswith("_old_")`` check never matched them, so a rotated-out
        # private key could win the dict slot over the current key depending
        # on listdir order. Match the timestamp-anchored backup shape
        # instead; agent ids containing a literal ``_old_`` still load.
        backup_re = re.compile(r"_old_.+_\d{14}\.json$")
        try:
            for filename in os.listdir(self.keys_dir):
                if filename.endswith(".json") and not backup_re.search(filename):
                    filepath = os.path.join(self.keys_dir, filename)
                    with open(filepath) as f:
                        data = json.load(f)
                        key_pair = AgentKeyPair.from_dict(data)
                        self.key_pairs[key_pair.agent_id] = key_pair
            logger.info("Loaded %s key pairs", len(self.key_pairs))
        except _OPS_ERRORS as e:
            logger.error("Error loading keys: %s", e)


_encryptor: MessageEncryptor | None = None


def get_encryptor() -> MessageEncryptor:
    """Get global encryptor instance"""
    global _encryptor
    if _encryptor is None:
        _encryptor = MessageEncryptor()
    return _encryptor
