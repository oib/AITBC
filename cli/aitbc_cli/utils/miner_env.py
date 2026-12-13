"""Local miner service environment resolution.

Miner-facing CLI writes authenticate with the miner service API key, not a
wallet-login client JWT. The miner unit and env file are the canonical local
sources for that credential and identity; this module centralizes the small
parser so operational commands do not each scrape ``/etc/aitbc`` differently.
"""

from __future__ import annotations

import json
import os

MINER_ENV_FILE = "/etc/aitbc/aitbc-miner.env"
MINER_UNIT_FILE = "/opt/aitbc/apps/miner/aitbc-miner.service"

_MINER_ENV_KEYS = (
    "MINER_ID",
    "MINER_API_KEY",
    "MINER_AUTH_TOKEN",
    "MINER_API_KEYS",
    "AITBC_API_KEY",
    "MINER_WALLET_ADDRESS",
    "SHOP_WALLET_ADDRESS",
)


def parse_env_assignment(line: str) -> tuple[str, str] | None:
    """Parse one shell-style or systemd ``Environment=`` assignment."""
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    if line.startswith("Environment="):
        line = line.split("=", 1)[1].strip().strip("'\"")
    key, value = line.split("=", 1)
    key, value = key.strip().strip("'\""), value.strip().strip("'\"")
    if key in _MINER_ENV_KEYS and value:
        return key, value
    return None


def miner_env(env_file: str = MINER_ENV_FILE, unit_file: str = MINER_UNIT_FILE) -> dict[str, str]:
    """Return miner identity, auth key, and payout-wallet fields.

    Real environment variables win over file values; the env file wins over
    the unit file. Unreadable files are treated as absent because these paths
    exist only on miner/shop nodes.
    """
    values: dict[str, str] = {}
    for key in _MINER_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            values[key] = value
    for path in (env_file, unit_file):
        try:
            with open(path) as handle:
                for raw in handle:
                    parsed = parse_env_assignment(raw)
                    if parsed and parsed[0] not in values:
                        values[parsed[0]] = parsed[1]
        except OSError:
            continue
    return values


def _first_api_key(raw: str) -> str | None:
    """Normalize singular, JSON-list, and comma-list miner key config."""
    raw = raw.strip().strip("'\"")
    if not raw:
        return None
    if raw.startswith("["):
        try:
            keys = json.loads(raw)
        except json.JSONDecodeError:
            keys = None
        if isinstance(keys, list) and keys:
            return str(keys[0])
    return raw.split(",", 1)[0].strip().strip("'\"") or None


def miner_api_key() -> str | None:
    """Return the local miner service API key when this host has one."""
    values = miner_env()
    for key in ("MINER_API_KEY", "MINER_AUTH_TOKEN", "MINER_API_KEYS", "AITBC_API_KEY"):
        value = values.get(key)
        if value:
            resolved = _first_api_key(value) if key == "MINER_API_KEYS" else value
            if resolved:
                return resolved
    return None
