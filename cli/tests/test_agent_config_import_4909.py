"""#4909 CLI-AGENT-IMPORT-DUP-ID-1: config-import must not mint ambiguous ids.

Game 3 S10: ``agent config-export`` + ``config-import --name g3-restored``
left two local configs sharing one ``agent_id``; every ``--agent-id`` command
then failed "matches multiple local agent configs" and ``agent register``
additionally dumped a Python traceback via the exc_info warning log.

The import now remaps a colliding ``agent_id`` to a fresh ``agent_<8hex>``
(same shape the SDK mints), keeps the id when nothing collides (true restore),
and ``register_agent`` returns the ambiguity as a plain error — no traceback.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from aitbc_cli.commands import agent_sdk


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    d = tmp_path / "agents"
    d.mkdir()
    monkeypatch.setattr(agent_sdk, "get_agent_config_dir", lambda: d)
    return d


def _agent_data(agent_id: str, name: str) -> dict:
    return {
        "agent_id": agent_id,
        "name": name,
        "address": "0x" + "ab" * 20,
        "agent_type": "provider",
        "capabilities": {"compute_type": "inference"},
    }


def _write_agent(config_dir: Path, filename: str, data: dict) -> None:
    (config_dir / filename).write_text(json.dumps(data))


def _export_file(tmp_path: Path, data: dict) -> str:
    src = tmp_path / "export.json"
    src.write_text(json.dumps(data))
    return str(src)


class TestImportAgentIdCollision:
    def test_colliding_agent_id_is_remapped(self, agent_dir, tmp_path):
        _write_agent(agent_dir, "orig.json", _agent_data("agent_dup0001", "orig"))
        src = _export_file(tmp_path, _agent_data("agent_dup0001", "orig"))

        result = agent_sdk.import_agent_config(src, name="restored")

        assert result["success"] is True
        assert result["agent_id_remapped_from"] == "agent_dup0001"
        new_id = result["agent_id"]
        assert new_id != "agent_dup0001"
        assert new_id.startswith("agent_") and len(new_id) == len("agent_") + 8

        imported = json.loads((agent_dir / "restored.json").read_text())
        assert imported["agent_id"] == new_id
        # the original config is untouched and still resolvable by its id
        orig = agent_sdk._load_agent_config("agent_dup0001")
        restored = agent_sdk._load_agent_config(new_id)
        assert orig is not None and orig["name"] == "orig"
        assert restored is not None and restored["name"] == "restored"

    def test_no_collision_keeps_agent_id(self, agent_dir, tmp_path):
        src = _export_file(tmp_path, _agent_data("agent_uniq0002", "fresh"))

        result = agent_sdk.import_agent_config(src)

        assert result["success"] is True
        assert "agent_id_remapped_from" not in result
        assert result["agent_id"] == "agent_uniq0002"
        loaded = agent_sdk._load_agent_config("agent_uniq0002")
        assert loaded is not None and loaded["name"] == "fresh"

    def test_reimport_over_same_name_keeps_id(self, agent_dir, tmp_path):
        # The target file itself holds the id — overwriting it is a restore,
        # not a duplicate, so the id must survive.
        _write_agent(agent_dir, "mine.json", _agent_data("agent_same0003", "mine"))
        src = _export_file(tmp_path, _agent_data("agent_same0003", "mine"))

        result = agent_sdk.import_agent_config(src, name="mine")

        assert result["success"] is True
        assert "agent_id_remapped_from" not in result
        loaded = agent_sdk._load_agent_config("agent_same0003")
        assert loaded is not None and loaded["name"] == "mine"


class TestRegisterAmbiguityIsQuiet:
    def test_duplicate_agent_id_returns_error_without_traceback(self, agent_dir, caplog):
        _write_agent(agent_dir, "a.json", _agent_data("agent_dup0004", "a"))
        _write_agent(agent_dir, "b.json", _agent_data("agent_dup0004", "b"))
        config = MagicMock(chain_id="ait-test", api_key=None)

        with (
            patch.object(agent_sdk, "get_config", return_value=config),
            patch.object(agent_sdk, "auth_client_kwargs", return_value={}),
            caplog.at_level("WARNING"),
        ):
            result = asyncio.run(agent_sdk.register_agent("agent_dup0004", "http://coord:8107"))

        assert "error" in result
        assert "matches multiple local agent configs" in result["error"]
        # the ambiguity is a user error — no exc_info traceback on the log
        assert all(r.exc_info is None for r in caplog.records)
