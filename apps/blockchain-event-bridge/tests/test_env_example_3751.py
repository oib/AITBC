"""Pins for #3751: .env.example must mirror the unit/config reality.

The example used to re-enable the CE-009 transaction subscription, carry
ports that disagree with the unit, advertise a dead ENABLE_POLLING key and a
memory gossip backend that can never hear the node, and the README was a
June skeleton stub. These tests pin the corrected contract.
"""

from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
EXAMPLE = APP / ".env.example"
UNIT = APP / "aitbc-blockchain-event-bridge.service"
README = APP / "README.md"


def _example_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for line in EXAMPLE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            keys[k.strip()] = v.strip()
    return keys


def _unit_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in UNIT.read_text().splitlines():
        m = re.match(r'Environment="?([A-Z_]+)=(.*?)"?$', line.strip())
        if m:
            env[m.group(1)] = m.group(2)
    return env


def test_example_keeps_ce009_transaction_subscription_off() -> None:
    """SUBSCRIBE_TRANSACTIONS must stay false — the topic is unauthenticated."""
    assert _example_keys().get("SUBSCRIBE_TRANSACTIONS") == "false"


def test_example_ports_match_the_unit() -> None:
    """Example URLs/ports come from the unit's Environment= lines."""
    unit = _unit_env()
    example = _example_keys()
    assert example["BLOCKCHAIN_RPC_URL"] == unit["BLOCKCHAIN_RPC_URL"]
    # COORDINATOR_API_URL is retired with the action-handler layer (#3745):
    # parity now means absent from both.
    assert "COORDINATOR_API_URL" not in example
    assert "COORDINATOR_API_URL" not in unit


def test_example_gossip_backend_reaches_the_node() -> None:
    """'memory' is in-process only — the example must point at a real bus."""
    example = _example_keys()
    assert example.get("GOSSIP_BACKEND", "memory") != "memory"


def test_example_has_no_dead_or_dead_port_keys() -> None:
    """ENABLE_POLLING is not a Settings field; BIND_* configure nothing
    (uvicorn --host/--port in ExecStart owns the bind)."""
    keys = _example_keys()
    assert "ENABLE_POLLING" not in keys
    assert "BIND_HOST" not in keys
    assert "BIND_PORT" not in keys


def test_settings_has_no_bind_host_port_fields() -> None:
    """The dead bind_host/bind_port Settings fields are gone (#3751)."""
    from blockchain_event_bridge.config import Settings

    fields = Settings.model_fields
    assert "bind_host" not in fields
    assert "bind_port" not in fields


def test_unit_carries_no_dead_bind_env() -> None:
    """The unit must not export BIND_HOST/BIND_PORT that nothing reads."""
    env = _unit_env()
    assert "BIND_HOST" not in env
    assert "BIND_PORT" not in env
    assert "--port 8205" in UNIT.read_text()


def test_readme_is_real_documentation() -> None:
    """The June skeleton stub is replaced by what the service actually does."""
    text = README.read_text()
    assert "Skeleton stub" not in text
    assert "16 Python file" not in text
    assert "CE-009" in text
    assert "8205" in text
