"""PLAYER-G3-EDGE-SERVE-AGENT-NAME-1 (#4936):
``edge serve submit-request --agent-id <name>`` used the ref literally, so
an agent *name* that ``agent register`` accepts failed the wallet-bound
login with "Agent 'scenario-sender' is not registered" — register resolves
name/config-file to the registered UUID via the local agent directory,
submit-request now does the same before minting the token.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import aitbc_cli.commands.edge as edge
from aitbc_cli.commands import agent_sdk

ADDRESS = "0x" + "ab" * 20
PRIVATE_KEY = "cd" * 32
AGENT_UUID = "agent_9f8e7d6c5b4a"


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    """Redirect the local agent config dir into tmp_path (same pattern as
    test_agent_2223)."""
    d = tmp_path / "agents"
    d.mkdir()
    monkeypatch.setattr(agent_sdk, "get_agent_config_dir", lambda: d)
    return d


@pytest.fixture
def wallet_and_client(monkeypatch):
    """Signing wallet present; agent_client + login attempt captured."""
    monkeypatch.setattr(edge, "load_signing_wallet", lambda *a, **k: (ADDRESS, PRIVATE_KEY))
    monkeypatch.setattr(edge, "get_config", lambda: MagicMock(api_key=None))
    monkeypatch.setattr(edge, "resolve_coordinator_url", lambda *a, **k: "http://coord")
    monkeypatch.setattr(edge, "AITBCHTTPClient", lambda **k: MagicMock())
    attempts: list[str] = []

    def _login(_client, candidate, _address, _key):
        attempts.append(candidate)
        return "jwt-token", ""

    monkeypatch.setattr(edge, "_agent_login_candidate", _login)
    return attempts


def _write_agent(config_dir: Path, filename: str, agent_id: str, name: str) -> None:
    (config_dir / filename).write_text(
        json.dumps(
            {
                "agent_id": agent_id,
                "name": name,
                "address": ADDRESS,
                "agent_type": "provider",
                "capabilities": {"compute_type": "inference"},
            }
        )
    )


def test_agent_name_resolves_to_registered_id(agent_dir, wallet_and_client):
    """The player's repro: --agent-id scenario-sender must reach the login
    as the config's registered UUID, not the literal name."""
    _write_agent(agent_dir, "scenario-sender.json", AGENT_UUID, "scenario-sender")

    token = edge._paid_compute_agent_token(None, "scenario-sender", None, None, None, False)

    assert token == "jwt-token"
    assert wallet_and_client == [AGENT_UUID]


def test_raw_agent_id_passes_through_resolution(agent_dir, wallet_and_client):
    """An id that also exists as a local config resolves to itself."""
    _write_agent(agent_dir, "scenario-sender.json", AGENT_UUID, "scenario-sender")

    token = edge._paid_compute_agent_token(None, AGENT_UUID, None, None, None, False)

    assert token == "jwt-token"
    assert wallet_and_client == [AGENT_UUID]


def test_unknown_ref_passes_through_and_hints_id(agent_dir, wallet_and_client, monkeypatch):
    """done_when arm 2: a ref with no local config still reaches the login
    verbatim; when it fails, the abort tells the user to pass the id."""
    monkeypatch.setattr(edge, "_agent_login_candidate", lambda *a: (None, f"{a[1]}: Agent is not registered"))

    with pytest.raises(Exception) as excinfo:
        edge._paid_compute_agent_token(None, "ghost-agent", None, None, None, False)

    detail = str(excinfo.value)
    assert "ghost-agent" in detail
    assert "registered agent id" in detail


def test_ambiguous_local_name_aborts(agent_dir, wallet_and_client):
    """Same ValueError contract as `agent register` — never guess."""
    _write_agent(agent_dir, "a.json", "agent_1", "dup")
    _write_agent(agent_dir, "b.json", "agent_2", "dup")

    with pytest.raises(Exception, match="multiple local agent configs"):
        edge._paid_compute_agent_token(None, "dup", None, None, None, False)
