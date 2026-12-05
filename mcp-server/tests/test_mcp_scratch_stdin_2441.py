"""#2441: scalar env names, stdin forwarding, and /var/tmp scratch-file tool."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aitbc_mcp_server as mcp_server  # noqa: E402

# (registers aitbc_scratch_file)
import aitbc_mcp_scratch_tools  # noqa: E402,F401

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent


def _isolated_server():
    """Fresh module instance — test_aitbc_mcp_cli_tools replaces
    ``mcp_server._run_remote`` process-wide, so real-runner tests need an
    isolated copy (same pattern as test_aitbc_mcp_server)."""
    spec = importlib.util.spec_from_file_location("aitbc_mcp_server_isolated_2441", MCP_SERVER_DIR / "aitbc_mcp_server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _completed(stdout: str = "{}", stderr: str = "", returncode: int = 0):
    return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)


class TestScalarEnvNames:
    def _capture(self):
        captured: list[tuple] = []

        def fake(host, command, timeout=60, **kwargs):
            captured.append((command, kwargs))
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        return captured, mock.patch.object(mcp_server, "_run_remote", fake)

    def test_shop_wallet_address_scalar_accepted(self):
        captured, patcher = self._capture()
        with patcher:
            result = json.loads(
                mcp_server.read_aitbc_cli(
                    group="ai",
                    subcommand=["jobs"],
                    env={"SHOP_WALLET_ADDRESS": "0xAbCdEf0123456789abcdef0123456789abcdef01"},
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        assert captured[0][0].startswith("SHOP_WALLET_ADDRESS=0xAbCdEf0123456789abcdef0123456789abcdef01 ")

    def test_default_wallet_name_scalar_accepted(self):
        captured, patcher = self._capture()
        with patcher:
            result = json.loads(
                mcp_server.run_aitbc_cli(
                    group="agent",
                    subcommand="register",
                    env={"AITBC_DEFAULT_WALLET": "scratch-shop"},
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        assert "AITBC_DEFAULT_WALLET=scratch-shop" in captured[0][0]

    def test_scalar_value_with_control_chars_refused(self):
        result = json.loads(
            mcp_server.read_aitbc_cli(
                group="wallet",
                subcommand=["list"],
                env={"SHOP_WALLET_ADDRESS": "0x1234\nEVIL=1"},
                host="node2",
            )
        )
        assert "control characters" in result["error"]

    def test_scalar_value_empty_and_oversize_refused(self):
        for value in ("", "x" * 300):
            result = json.loads(
                mcp_server.read_aitbc_cli(
                    group="wallet",
                    subcommand=["list"],
                    env={"AITBC_DEFAULT_WALLET": value},
                    host="node2",
                )
            )
            assert "scalar value" in result["error"]

    def test_secret_names_still_refused(self):
        for name in ("TRADING_API_KEY", "AITBC_API_KEY", "SHOP_WALLET_PASSWORD"):
            result = json.loads(
                mcp_server.read_aitbc_cli(
                    group="wallet",
                    subcommand=["list"],
                    env={name: "whatever"},
                    host="node2",
                )
            )
            assert "not allowed" in result["error"], name

    def test_path_valued_aitbc_var_still_needs_scratch_path(self):
        result = json.loads(
            mcp_server.read_aitbc_cli(
                group="wallet",
                subcommand=["list"],
                env={"AITBC_WALLET_DIR": "/var/lib/aitbc/wallets"},
                host="node2",
            )
        )
        assert "under /var/tmp" in result["error"]


class TestRunStdin:
    def test_stdin_forwarded_to_run_remote(self):
        captured: list[dict] = []

        def fake(host, command, timeout=60, **kwargs):
            captured.append(kwargs)
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        with mock.patch.object(mcp_server, "_run_remote", fake):
            result = json.loads(
                mcp_server.run_aitbc_cli(
                    group="exchange",
                    subcommand="withdraw-eth",
                    args=["0xabc"],
                    options={"amount": "1"},
                    stdin="correct horse battery staple\n",
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        assert captured[0].get("stdin_text") == "correct horse battery staple\n"
        # stdin content must not leak into the echoed command
        assert "correct horse" not in result.get("command", "")

    def test_stdin_oversize_refused(self):
        result = json.loads(
            mcp_server.run_aitbc_cli(
                group="wallet",
                subcommand="list",
                stdin="x" * (mcp_server.STDIN_MAX_LEN + 1),
                dry_run=False,
                confirm=True,
                host="node2",
            )
        )
        assert "stdin exceeds" in result["error"]

    def test_dry_run_with_stdin_does_not_execute(self):
        with mock.patch.object(mcp_server, "_run_remote") as run:
            result = json.loads(
                mcp_server.run_aitbc_cli(
                    group="wallet",
                    subcommand="list",
                    stdin="n\n",
                    dry_run=True,
                    host="node2",
                )
            )
        assert result["dry_run"] is True
        run.assert_not_called()

    def test_local_run_remote_passes_input(self):
        server = _isolated_server()
        run = mock.Mock(return_value=_completed())
        with (
            mock.patch.object(server, "_is_local_host", return_value=True),
            mock.patch.object(server.subprocess, "run", run),
        ):
            server._run_remote("localhost", "aitbc wallet list", stdin_text="yes\n")
        assert run.call_args.kwargs.get("input") == "yes\n"

    def test_ssh_run_remote_passes_input(self):
        server = _isolated_server()
        run = mock.Mock(return_value=_completed())
        with (
            mock.patch.object(server, "_is_local_host", return_value=False),
            mock.patch.object(server, "_ssh_opts", return_value=[]),
            mock.patch.object(server, "_role_for_host", return_value="shop"),
            mock.patch.object(server.subprocess, "run", run),
        ):
            server._run_remote("node2", "aitbc wallet list", stdin_text="yes\n")
        assert run.call_args.kwargs.get("input") == "yes\n"

    def test_no_stdin_keeps_devnull(self):
        server = _isolated_server()
        run = mock.Mock(return_value=_completed())
        with (
            mock.patch.object(server, "_is_local_host", return_value=True),
            mock.patch.object(server.subprocess, "run", run),
        ):
            server._run_remote("localhost", "aitbc wallet list")
        import subprocess as sp

        assert run.call_args.kwargs.get("stdin") == sp.DEVNULL
        assert "input" not in run.call_args.kwargs

    def test_local_oserror_returns_error_envelope(self):
        """#2505: E2BIG and friends must not propagate out of the tool."""
        server = _isolated_server()
        run = mock.Mock(side_effect=OSError(7, "Argument list too long"))
        with (
            mock.patch.object(server, "_is_local_host", return_value=True),
            mock.patch.object(server.subprocess, "run", run),
        ):
            result = server._run_remote("localhost", "aitbc wallet list")
        assert result["returncode"] == -1
        assert "Argument list too long" in result["stderr"]

    def test_ssh_oserror_returns_error_envelope(self):
        server = _isolated_server()
        run = mock.Mock(side_effect=OSError(7, "Argument list too long"))
        with (
            mock.patch.object(server, "_is_local_host", return_value=False),
            mock.patch.object(server, "_ssh_opts", return_value=[]),
            mock.patch.object(server, "_role_for_host", return_value="shop"),
            mock.patch.object(server.subprocess, "run", run),
        ):
            result = server._run_remote("node2", "aitbc wallet list")
        assert result["returncode"] == -1
        assert "Argument list too long" in result["stderr"]


class TestScratchFileTool:
    def _fake_remote(self, captured):
        def fake(host, command, timeout=60, **kwargs):
            captured.append(command)
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        return fake

    def test_path_outside_scratch_refused(self):
        for bad in ("/etc/passwd", "/var/tmp/../etc/x", "/var/lib/aitbc/wallets/default.json", "relative/x", "/var/tmpx/y"):
            result = json.loads(mcp_server.aitbc_scratch_file(action="read", path=bad, host="node2"))
            assert "under" in result["error"] or "/var/tmp" in result["error"], bad

    def test_write_payload_rides_stdin_not_argv(self):
        """#2505: the base64 payload must reach the child on stdin — a single
        argv string is capped at MAX_ARG_STRLEN (~128 KiB), so writes above
        ~96 KiB raised OSError E2BIG."""
        captured: list[tuple] = []

        def fake(host, command, timeout=60, **kwargs):
            captured.append((command, kwargs))
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake):
            result = json.loads(
                mcp_server.aitbc_scratch_file(
                    action="write",
                    path="/var/tmp/s76/quote.json",
                    content='{"price": "1.5"}',
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        cmd, kwargs = captured[0]
        # single python3 -c invocation: works via remote shell AND local execvp
        assert cmd.startswith("python3 -c ")
        assert "/var/tmp/s76/quote.json" in cmd
        # payload is NOT in argv — it travels on stdin_text
        assert base64.b64encode(b'{"price": "1.5"}').decode() not in cmd
        assert kwargs.get("stdin_text") == base64.b64encode(b'{"price": "1.5"}').decode()
        # content must not appear raw in the shell command
        assert '"price"' not in cmd

    def test_write_large_payload_stays_off_argv(self):
        """#2505 regression: a ~100 KiB write (b64 > MAX_ARG_STRLEN) must
        still produce a small argv and carry the payload on stdin."""
        payload = "x" * 100 * 1024
        captured: list[tuple] = []

        def fake(host, command, timeout=60, **kwargs):
            captured.append((command, kwargs))
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake):
            result = json.loads(
                mcp_server.aitbc_scratch_file(
                    action="write",
                    path="/var/tmp/s76/big.txt",
                    content=payload,
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        cmd, kwargs = captured[0]
        assert len(cmd) < 4096  # argv stays tiny regardless of payload size
        assert kwargs.get("stdin_text") == base64.b64encode(payload.encode()).decode()

    def test_write_content_base64_binary(self):
        captured: list[tuple] = []
        payload = base64.b64encode(b"\x00\x01\x02binary").decode()

        def fake(host, command, timeout=60, **kwargs):
            captured.append((command, kwargs))
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake):
            result = json.loads(
                mcp_server.aitbc_scratch_file(
                    action="write",
                    path="/var/tmp/s76/blob.bin",
                    content_base64=payload,
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert result["returncode"] == 0
        cmd, kwargs = captured[0]
        # the re-encoded bytes ride stdin, not the command line
        assert base64.b64encode(b"\x00\x01\x02binary").decode() not in cmd
        assert kwargs.get("stdin_text") == base64.b64encode(b"\x00\x01\x02binary").decode()

    def test_write_both_content_forms_refused(self):
        result = json.loads(
            mcp_server.aitbc_scratch_file(
                action="write",
                path="/var/tmp/x",
                content="a",
                content_base64="YQ==",
                host="node2",
            )
        )
        assert "not both" in result["error"]

    def test_write_requires_content_and_size_cap(self):
        result = json.loads(mcp_server.aitbc_scratch_file(action="write", path="/var/tmp/x", host="node2"))
        assert "required for action='write'" in result["error"]
        result = json.loads(
            mcp_server.aitbc_scratch_file(
                action="write",
                path="/var/tmp/x",
                content="x" * (aitbc_mcp_scratch_tools.SCRATCH_WRITE_MAX_BYTES + 1),
                host="node2",
            )
        )
        assert "exceeds" in result["error"]

    def test_read_parses_size_and_decodes_base64(self):
        body = base64.b64encode(b'{"ok": true}').decode()

        def fake(host, command, timeout=60, **kwargs):
            return {
                "host": host,
                "command": command,
                "returncode": 0,
                "stdout": f"11\n{body}",
                "stderr": "",
            }

        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake):
            result = json.loads(mcp_server.aitbc_scratch_file(action="read", path="/var/tmp/q.json", host="node2"))
        assert result["size_bytes"] == 11
        assert result["stdout"] == '{"ok": true}'
        assert result["encoding"] == "utf-8"
        assert "truncated" not in result

    def test_read_truncates_and_binary_falls_back_to_base64(self):
        big = aitbc_mcp_scratch_tools.SCRATCH_READ_MAX_BYTES + 5
        body = base64.b64encode(b"\x00\x01\x02\xff").decode()

        def fake(host, command, timeout=60, **kwargs):
            return {
                "host": host,
                "command": command,
                "returncode": 0,
                "stdout": f"{big}\n{body}",
                "stderr": "",
            }

        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake):
            result = json.loads(mcp_server.aitbc_scratch_file(action="read", path="/var/tmp/big.bin", host="node2"))
        assert result["size_bytes"] == big
        assert result["truncated"] is True
        assert result["encoding"] == "base64"
        assert result["content_base64"] == body
        assert result["stdout"] == ""

    def test_delete_and_list_commands(self):
        captured: list[str] = []
        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", self._fake_remote(captured)):
            json.loads(
                mcp_server.aitbc_scratch_file(action="delete", path="/var/tmp/s/x", dry_run=False, confirm=True, host="node2")
            )
            json.loads(mcp_server.aitbc_scratch_file(action="list", path="/var/tmp/s", host="node2"))
        # #2498: delete/list are python snippets too — the realpath guard must
        # run inside the same single invocation (no && chaining allowed).
        assert captured[0].startswith("python3 -c ")
        assert "/var/tmp/s/x" in captured[0] and "os.remove" in captured[0]
        assert captured[1].startswith("python3 -c ")
        assert "/var/tmp/s" in captured[1] and "os.listdir" in captured[1]

    def test_scratch_root_itself_allowed_for_list(self):
        captured: list[str] = []
        with mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", self._fake_remote(captured)):
            result = json.loads(mcp_server.aitbc_scratch_file(action="list", path="/var/tmp", host="node2"))
        assert result["returncode"] == 0
        assert "/var/tmp" in captured[0]


class TestScratchFileConfirmGate:
    """#2792: write/delete mutate node state and must require
    dry_run=false + confirm=true like every other mutating tool."""

    def _spy(self):
        captured: list[str] = []

        def fake(host, command, timeout=60, **kwargs):
            captured.append(command)
            return {"host": host, "command": command, "returncode": 0, "stdout": "{}", "stderr": ""}

        return captured, mock.patch.object(aitbc_mcp_scratch_tools, "_run_remote", fake)

    def test_write_dry_run_previews_without_executing(self):
        captured, patcher = self._spy()
        with patcher:
            out = json.loads(mcp_server.aitbc_scratch_file(action="write", path="/var/tmp/s/x", content="data", host="node2"))
        assert "dry_run" in json.dumps(out).lower() or "command" in out
        assert captured == []

    def test_write_requires_confirm(self):
        captured, patcher = self._spy()
        with patcher:
            out = json.loads(
                mcp_server.aitbc_scratch_file(action="write", path="/var/tmp/s/x", content="data", dry_run=False, host="node2")
            )
        assert "Confirmation required" in out.get("error", "")
        assert captured == []

    def test_delete_requires_confirm(self):
        captured, patcher = self._spy()
        with patcher:
            out = json.loads(mcp_server.aitbc_scratch_file(action="delete", path="/var/tmp/s/x", dry_run=False, host="node2"))
        assert "Confirmation required" in out.get("error", "")
        assert captured == []

    def test_write_executes_with_dry_run_false_and_confirm(self):
        captured, patcher = self._spy()
        with patcher:
            out = json.loads(
                mcp_server.aitbc_scratch_file(
                    action="write",
                    path="/var/tmp/s/x",
                    content="data",
                    dry_run=False,
                    confirm=True,
                    host="node2",
                )
            )
        assert out["returncode"] == 0
        assert len(captured) == 1

    def test_read_and_list_ignore_the_gate(self):
        captured, patcher = self._spy()
        with patcher:
            json.loads(mcp_server.aitbc_scratch_file(action="read", path="/var/tmp/s/x", host="node2"))
            json.loads(mcp_server.aitbc_scratch_file(action="list", path="/var/tmp/s", host="node2"))
        assert len(captured) == 2
