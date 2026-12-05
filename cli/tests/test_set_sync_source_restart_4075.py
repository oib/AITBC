"""AUDIT-BN-FORCE-SYNC-SET-SOURCE-UNITS-1 (#4075): ``network set-sync-source``
used to run one ``systemctl restart`` over a hard-coded unit list, so a host
missing ``aitbc-blockchain-p2p`` reported failure even though the installed
units restarted. Each unit is now probed and restarted independently."""

import json
from unittest.mock import Mock

from click.testing import CliRunner

from aitbc_cli.commands import network as network_mod
from aitbc_cli.core.main import cli


def _env_file(tmp_path):
    env = tmp_path / "node.env"
    env.write_text("BLOCKCHAIN_RPC_URL=https://old.example.net\n")
    return str(env)


def _invoke(env_file: str):
    return CliRunner().invoke(
        cli,
        [
            "--output",
            "json",
            "network",
            "set-sync-source",
            "--url",
            "https://new.example.net",
            "--env-file",
            env_file,
        ],
    )


def _systemctl_router(loaded: set[str], fail: dict[str, str] | None = None):
    """Fake ``systemctl``: ``show -p LoadState`` answers per-unit, ``restart``
    succeeds for loaded units unless named in ``fail``."""
    fail = fail or {}

    def _run(cmd, **kwargs):
        if cmd[:3] == ["systemctl", "show", "-p"]:
            unit = cmd[-1]
            state = "loaded" if unit in loaded else "not-found"
            return Mock(returncode=0, stdout=f"{state}\n", stderr="")
        if cmd[:2] == ["systemctl", "restart"]:
            unit = cmd[2]
            if unit in fail:
                from subprocess import CalledProcessError

                raise CalledProcessError(1, cmd, stderr=fail[unit])
            return Mock(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    return _run


def test_set_sync_source_skips_absent_units(tmp_path, monkeypatch):
    """p2p absent (the reported defect): node+rpc restart, p2p is skipped,
    status stays ok."""
    monkeypatch.setattr(
        network_mod.subprocess,
        "run",
        _systemctl_router({"aitbc-blockchain-node", "aitbc-blockchain-rpc"}),
    )
    result = _invoke(_env_file(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    data = payload.get("data", payload)
    assert data["status"] == "ok"
    assert sorted(data["services_restarted"]) == ["aitbc-blockchain-node", "aitbc-blockchain-rpc"]
    assert data["services_skipped"] == ["aitbc-blockchain-p2p"]


def test_set_sync_source_reports_per_unit_failures(tmp_path, monkeypatch):
    """A restart failure on one unit is reported by name without hiding the
    units that did restart."""
    monkeypatch.setattr(
        network_mod.subprocess,
        "run",
        _systemctl_router(
            {"aitbc-blockchain-node", "aitbc-blockchain-p2p", "aitbc-blockchain-rpc"},
            fail={"aitbc-blockchain-rpc": "Job for aitbc-blockchain-rpc.service failed"},
        ),
    )
    result = _invoke(_env_file(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    data = payload.get("data", payload)
    assert data["status"] == "error"
    assert sorted(data["services_restarted"]) == ["aitbc-blockchain-node", "aitbc-blockchain-p2p"]
    assert "aitbc-blockchain-rpc" in data["error"]
    assert "failed" in data["error"]["aitbc-blockchain-rpc"]


def test_set_sync_source_no_units_installed(tmp_path, monkeypatch):
    """Nothing installed -> explicit error, never a silent ok."""
    monkeypatch.setattr(network_mod.subprocess, "run", _systemctl_router(set()))
    result = _invoke(_env_file(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    data = payload.get("data", payload)
    assert data["status"] == "error"
    assert "no blockchain services" in data["error"]
