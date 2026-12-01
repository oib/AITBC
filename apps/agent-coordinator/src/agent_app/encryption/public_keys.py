"""
Public key registry for the Agent Coordinator.

Public keys can be registered by agents and fetched by the encryptor at
runtime.  Registrations are validated (PEM RSA, the only shape
``MessageEncryptor`` accepts) and persisted to a JSON file under the data
directory so a restart cannot silently empty the registry — an empty
registry let any principal win the first-write race for any agent_id
(#3431).  The in-memory dict remains the runtime truth; the file is
rewritten atomically on every registration.
"""

from __future__ import annotations

import base64
import json
import threading
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from aitbc.aitbc_logging import get_logger
from aitbc.constants import DATA_DIR

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)

# agent_id -> {"public_key": bytes, "key_id": str, "created_at": str,
#              "identity_address": str | None}
PUBLIC_KEY_REGISTRY: dict[str, dict[str, Any]] = {}

# #3431: the registry survives restarts — without persistence every boot
# re-opened the first-write race for every agent_id. Lives next to the
# service's SQLite DB so it inherits the same AITBC_DATA_DIR override.
_REGISTRY_PATH = DATA_DIR / "data" / "agent_public_keys.json"
_registry_lock = threading.Lock()


def validate_public_key(public_key: bytes) -> bool:
    """True when ``public_key`` parses as the RSA PEM key the encryptor uses."""
    try:
        key = serialization.load_pem_public_key(public_key)
    except _OPS_ERRORS:
        return False
    return isinstance(key, RSAPublicKey) and key.key_size >= 2048


def _load_persisted_registry() -> None:
    """Populate the in-memory registry from the persisted file, once."""
    try:
        raw = _REGISTRY_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return
    except _OPS_ERRORS as e:
        logger.error("Could not load persisted public key registry: %s", e)
        return
    if not isinstance(data, dict):
        logger.error("Persisted public key registry is not a JSON object; ignoring")
        return
    for agent_id, entry in data.items():
        try:
            PUBLIC_KEY_REGISTRY[str(agent_id)] = {
                "agent_id": str(agent_id),
                "public_key": base64.b64decode(entry["public_key"]),
                "key_id": entry.get("key_id", ""),
                "created_at": entry.get("created_at", ""),
                "identity_address": entry.get("identity_address"),
            }
        except _OPS_ERRORS as e:
            logger.error("Skipping corrupt public key registry entry for %s: %s", agent_id, e)


def _persist_registry() -> None:
    """Atomically rewrite the registry file from the in-memory dict."""
    payload = {
        agent_id: {
            "public_key": base64.b64encode(entry["public_key"]).decode("ascii"),
            "key_id": entry.get("key_id", ""),
            "created_at": entry.get("created_at", ""),
            "identity_address": entry.get("identity_address"),
        }
        for agent_id, entry in PUBLIC_KEY_REGISTRY.items()
    }
    _REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _REGISTRY_PATH.with_name(_REGISTRY_PATH.name + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp_path.replace(_REGISTRY_PATH)


_load_persisted_registry()


def register_public_key(agent_id: str, public_key: bytes, key_id: str = "", identity_address: str | None = None) -> bool:
    """Register a public key for an agent.

    ``identity_address`` records which registry-bound wallet authorized the
    registration (Phase C) — ``None`` for admin/operator and pre-auth writes.

    #3431: the key must parse as an RSA public key (the only shape
    ``MessageEncryptor`` accepts) and the write is persisted; a failed
    persist rolls the in-memory entry back so callers never see a
    registration that will not survive a restart.
    """
    if not validate_public_key(public_key):
        logger.error("Rejecting invalid public key for agent %s", agent_id)
        return False
    entry = {
        "agent_id": agent_id,
        "public_key": public_key,
        "key_id": key_id or f"{agent_id}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}",
        "created_at": datetime.now(UTC).isoformat(),
        "identity_address": identity_address,
    }
    with _registry_lock:
        prior = PUBLIC_KEY_REGISTRY.get(agent_id)
        PUBLIC_KEY_REGISTRY[agent_id] = entry
        try:
            _persist_registry()
        except _OPS_ERRORS as e:
            if prior is None:
                PUBLIC_KEY_REGISTRY.pop(agent_id, None)
            else:
                PUBLIC_KEY_REGISTRY[agent_id] = prior
            logger.error("Persisting public key registry failed for %s: %s", agent_id, e)
            return False
    logger.info("Registered public key for agent %s", agent_id)
    return True


def get_public_key(agent_id: str) -> bytes | None:
    """Fetch a public key for an agent from the registry."""
    entry = PUBLIC_KEY_REGISTRY.get(agent_id)
    if entry:
        # Registry values are dict[str, Any]; the "public_key" slot is only ever
        # written by register_public_key(), which takes bytes.
        public_key: bytes = entry["public_key"]
        return public_key
    return None


def get_all_public_keys() -> dict[str, dict[str, Any]]:
    """Return a shallow copy of the registry."""
    return dict(PUBLIC_KEY_REGISTRY)
