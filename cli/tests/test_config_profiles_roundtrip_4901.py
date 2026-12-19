"""CLI-CONFIG-PROFILE-DROPS-KEYS-1 (#4901): ``config profiles save`` wrote
only coordinator_api_url/agent_coordinator_url/timeout, so ``load`` restored
a three-key snapshot and every other ``config set`` key (edge_api_host,
chain_id, ...) was lost. The profile now snapshots the active config file
and ``load`` writes it back verbatim; secret-class keys are still dropped.
"""

from pathlib import Path

import yaml
from click.testing import CliRunner

from aitbc_cli.commands.config import config


def _env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "aitbc" / "profiles").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    cfg = tmp_path / "aitbc.yaml"
    monkeypatch.setenv("AITBC_CONFIG_FILE", str(cfg))
    return home, cfg


def _write(cfg: Path, data: dict) -> None:
    cfg.write_text(yaml.dump(data))


def _read(cfg: Path) -> dict:
    return yaml.safe_load(cfg.read_text()) or {}


def test_profile_roundtrip_preserves_all_set_keys(monkeypatch, tmp_path):
    home, cfg = _env(monkeypatch, tmp_path)
    runner = CliRunner()

    _write(
        cfg,
        {
            "coordinator_api_url": "http://hub.example:8201",
            "agent_coordinator_url": "http://hub.example:8107",
            "edge_api_host": "edge.example",
            "chain_id": "g3-chain",
            "timeout": 45,
        },
    )
    assert runner.invoke(config, ["profiles", "save", "--name", "p2"]).exit_code == 0

    # unset the extra keys, then load — the snapshot must restore them.
    _write(cfg, {"coordinator_api_url": "http://other:8201"})
    assert runner.invoke(config, ["profiles", "load", "--name", "p2"]).exit_code == 0

    restored = _read(cfg)
    assert restored["edge_api_host"] == "edge.example"
    assert restored["chain_id"] == "g3-chain"
    assert restored["timeout"] == 45
    assert restored["coordinator_api_url"] == "http://hub.example:8201"
    assert (home / ".config" / "aitbc" / "profiles" / "p2.yaml").exists()


def test_profile_save_drops_secret_class_keys(monkeypatch, tmp_path):
    home, cfg = _env(monkeypatch, tmp_path)
    runner = CliRunner()

    _write(cfg, {"coordinator_api_url": "http://hub:8201", "api_key": "sekret", "wallet_api_key": "k2"})
    assert runner.invoke(config, ["profiles", "save", "--name", "p3"]).exit_code == 0

    profile = yaml.safe_load((home / ".config" / "aitbc" / "profiles" / "p3.yaml").read_text())
    assert "api_key" not in profile
    assert "wallet_api_key" not in profile
    assert profile["coordinator_api_url"] == "http://hub:8201"


def test_profile_save_without_config_file_keeps_effective_fallback(monkeypatch, tmp_path):
    home, cfg = _env(monkeypatch, tmp_path)
    runner = CliRunner()

    assert runner.invoke(config, ["profiles", "save", "--name", "p4"]).exit_code == 0
    profile = yaml.safe_load((home / ".config" / "aitbc" / "profiles" / "p4.yaml").read_text())
    assert "coordinator_api_url" in profile
    assert "agent_coordinator_url" in profile
    assert "timeout" in profile
