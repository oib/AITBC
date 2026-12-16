"""Pins for #4772 — node registry add/list/remove consistency.

S61 game-2 replay (15 Dec, aitbc-test-n3) reported ``node add`` succeeding
while ``node list`` showed 0 matches for the new id and ``node remove
--force`` reported not-found. Forensics on n3 (exactly one registry file —
``/root/.aitbc/multichain_config.yaml``, code md5-identical to main, only
root has a usable home) plus a live repro show the registry round-trips
correctly: the observed symptom is consistent with probing ``node-1``
outside its add→remove window (steps 1-2 run before step 6) or under a
different user/HOME — the registry is per-user, not ephemeral and not
shared across users.

These pins lock the round-trip and the per-HOME isolation so a real
regression in add/list/remove visibility fails loudly.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from aitbc_cli.commands.node import node


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolate $HOME so the multichain registry lands under tmp_path."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "aitbc_cli.config.get_config",
        lambda: SimpleNamespace(blockchain_rpc_url="http://127.0.0.1:8202"),
    )
    monkeypatch.setattr("aitbc_cli.commands.node.main._live_local_node", lambda: None)
    return tmp_path


def _registry_path(home: Path) -> Path:
    return home / ".aitbc" / "multichain_config.yaml"


def _list_node_ids(runner, home) -> list[str]:
    result = runner.invoke(node, ["list", "--no-probe", "--format", "json"], obj={})
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    return [row["Node ID"] for row in rows]


def test_add_list_remove_roundtrip(home, runner):
    """add → list shows the entry → remove deletes it → gone from list+YAML."""
    result = runner.invoke(
        node,
        ["add", "--node-id", "node-1", "--endpoint", "http://localhost:8202"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    assert "node-1 added successfully" in result.output

    # The write must be visible to a fresh load — the exact surface the
    # S61 replay reported as inconsistent.
    assert "node-1" in _list_node_ids(runner, home)
    on_disk = yaml.safe_load(_registry_path(home).read_text())
    assert on_disk["nodes"]["node-1"]["endpoint"] == "http://localhost:8202"
    # The synthetic local-rpc mirror is never persisted (#2578).
    assert "local-rpc" not in on_disk["nodes"]

    result = runner.invoke(node, ["remove", "--node-id", "node-1", "--force"], obj={})
    assert result.exit_code == 0, result.output
    assert "node-1 removed successfully" in result.output

    assert "node-1" not in _list_node_ids(runner, home)
    on_disk = yaml.safe_load(_registry_path(home).read_text())
    assert "node-1" not in (on_disk.get("nodes") or {})

    # A second remove correctly reports not-found — the documented answer
    # once the entry is gone (the S61 'not found' observation class).
    result = runner.invoke(node, ["remove", "--node-id", "node-1", "--force"], obj={})
    assert result.exit_code != 0
    assert "not found" in result.output


def test_info_reports_not_found_before_add(home, runner):
    """Steps 1-2 probe node-1 before step 6 creates it — not-found is expected."""
    result = runner.invoke(node, ["info", "--node-id", "node-1"], obj={})
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_registry_is_per_home(home, runner, tmp_path, monkeypatch):
    """A different HOME sees a different registry — the cross-context trap.

    If add/list/remove ever run under different users (or HOME overrides),
    each resolves its own ``~/.aitbc/multichain_config.yaml``; the entry
    written under one HOME is invisible under another. Pin that isolation
    so the failure mode is understood, not mistaken for a write defect.
    """
    result = runner.invoke(
        node,
        ["add", "--node-id", "node-1", "--endpoint", "http://localhost:8202"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    assert "node-1" in _list_node_ids(runner, home)

    other_home = tmp_path / "other"
    other_home.mkdir()
    monkeypatch.setenv("HOME", str(other_home))
    assert "node-1" not in _list_node_ids(runner, other_home)
