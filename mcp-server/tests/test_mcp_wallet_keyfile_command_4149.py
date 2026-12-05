"""#4149 (AUDIT-MCPS-RUN-AITBC-COMMAND-BYPASSES-WALLET-KEYFILE-BOUND-1):
``run_aitbc_command`` took a verbatim ``aitbc ...`` argv straight to
``_run_remote``, so ``wallet export --destination=<any path>`` wrote key
material outside ``AITBC_MCP_WALLET_BACKUP_ROOT`` even with ``confirm=true``
— the #3082 bound lived only in ``_run_aitbc_cli``. The raw argv now goes
through the same bound: out-of-root destinations refuse, a missing one gets
the timestamped in-root default, and the run-time realpath/existence guard
still wraps the executed command.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aitbc_mcp_server as mcp_server  # noqa: E402
import aitbc_mcp_control_tools as control_tools  # noqa: E402


@pytest.fixture()
def backup_root(tmp_path, monkeypatch):
    root = tmp_path / "wallet-backups"
    monkeypatch.setattr(mcp_server, "WALLET_BACKUP_ROOT", str(root))
    return root


def _remote_spy():
    return mock.Mock(return_value={"host": "hub", "command": "", "returncode": 0, "stdout": "{}", "stderr": ""})


def _run_command(command: str, host: str = "hub"):
    """Drive run_aitbc_command with a pinned target and confirm=true."""
    with (
        mock.patch.object(control_tools, "_host_for_role", lambda role, host_override=None: host),
        mock.patch.object(control_tools, "_run_remote", _remote_spy()) as spy,
    ):
        out = json.loads(
            mcp_server.run_aitbc_command(
                role="hub",
                command=command,
                dry_run=False,
                confirm=True,
            )
        )
    return out, spy


class TestLeafDetection:
    @pytest.mark.parametrize(
        ("command", "leaf"),
        [
            ("wallet export", "export"),
            ("wallet backup --name genesis", "backup"),
            ("wallet --wallet-name genesis export", "export"),
            ("--output json wallet export", "export"),
            ("wallet --chain-id ait-devnet backup --name g", "backup"),
        ],
    )
    def test_detects_keyfile_leaf(self, command, leaf):
        import shlex

        tokens = shlex.split(command)
        assert mcp_server._wallet_keyfile_leaf_in_tokens(tokens) == leaf

    @pytest.mark.parametrize(
        "command",
        [
            "wallet balance",
            "wallet list",
            "wallet --wallet-name export balance",  # 'export' is an option value
            "wallet send --to 0xabc --amount 1",  # 'send' is the leaf
            "market list",
            "wallets export",  # not the wallet group
        ],
    )
    def test_ignores_non_keyfile_commands(self, command):
        import shlex

        assert mcp_server._wallet_keyfile_leaf_in_tokens(shlex.split(command)) is None


class TestRunAitbcCommandRefusals:
    @pytest.mark.parametrize(
        "command",
        [
            "wallet export --destination /etc/aitbc/stolen.json",
            "wallet export --destination=/root/.ssh/authorized_keys",
            "wallet backup --name genesis --destination /tmp/evil.json",
            "wallet export --destination relative/path.json",
            "wallet --wallet-name genesis export --destination /var/backups/aitbc/wallets/../../etc/evil.json",
        ],
    )
    def test_destination_outside_root_refused(self, backup_root, command):
        out, spy = _run_command(command)
        assert "under" in out.get("error", "")
        spy.assert_not_called()

    def test_non_wallet_command_unaffected(self, backup_root):
        out, spy = _run_command("wallet balance --wallet-name genesis")
        spy.assert_called_once()
        command = spy.call_args[0][1]
        assert "wallet balance" in command
        assert "--destination" not in command
        assert not command.startswith("python3 -c ")


class TestRunAitbcCommandAllowed:
    def test_explicit_destination_under_root_reaches_remote_with_guard(self, backup_root):
        dest = backup_root / "genesis-export.json"
        out, spy = _run_command(f"wallet export --destination {dest}")
        spy.assert_called_once()
        command = spy.call_args[0][1]
        # The user's split ``--destination <path>`` tokens pass through verbatim.
        assert f"--destination {dest}" in command
        # remote realpath/existence pre-flight precedes the aitbc command
        assert command.startswith("python3 -c ")
        assert "aitbc" in command.split("&&", 1)[1]

    def test_missing_destination_injected_under_root(self, backup_root):
        out, spy = _run_command("wallet --wallet-name genesis export")
        spy.assert_called_once()
        command = spy.call_args[0][1]
        assert f"--destination={backup_root}/genesis-export-" in command
        assert command.startswith("python3 -c ")

    def test_backup_missing_destination_uses_name(self, backup_root):
        out, spy = _run_command("wallet backup --name shop")
        spy.assert_called_once()
        command = spy.call_args[0][1]
        assert f"--destination={backup_root}/shop-backup-" in command

    def test_local_mode_existing_destination_refused_without_remote(self, backup_root):
        dest = backup_root / "taken.json"
        backup_root.mkdir(parents=True)
        dest.write_text("{}")
        out, spy = _run_command(f"wallet export --destination {dest}", host="localhost")
        assert "refused" in out.get("error", "")
        spy.assert_not_called()
