"""MEM-LATENT-BOUNDS-1 (#3860): MCP command-result envelopes carried
unbounded subprocess stdout/stderr — a runaway remote command could grow
the server's heap without limit. Captured streams are now truncated to a
bounded head+tail."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from unittest import mock


MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

# Import the real module once so the sibling tool modules finish
# initializing before the isolated copies below re-import them — the same
# ordering test_aitbc_mcp_server.py relies on (circular import otherwise
# leaves aitbc_mcp_node_tools partially initialized).
import aitbc_mcp_server  # noqa: F401,E402


def _load_isolated_server():
    """Load aitbc_mcp_server under a private name (same pattern as
    test_aitbc_mcp_server.py — the shared module's _run_remote may be
    patched by other test modules at import time)."""
    spec = importlib.util.spec_from_file_location("aitbc_mcp_server_cap", MCP_SERVER_DIR / "aitbc_mcp_server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestCapOutput:
    def test_under_cap_passes_through(self):
        server = _load_isolated_server()
        text, truncated = server._cap_output("hello", max_bytes=1024)
        assert text == "hello"
        assert truncated is False

    def test_over_cap_keeps_head_and_tail(self):
        server = _load_isolated_server()
        payload = "HEAD" + "x" * 9000 + "TAIL"
        text, truncated = server._cap_output(payload, max_bytes=1024)
        assert truncated is True
        assert len(text.encode()) <= 1024 + 64  # marker overhead slack
        assert "output truncated" in text
        assert text.startswith("HEAD")
        assert text.rstrip().endswith("TAIL")

    def test_empty_and_none(self):
        server = _load_isolated_server()
        assert server._cap_output("") == ("", False)
        assert server._cap_output(None) == ("", False)


class TestRunRemoteOutputCap:
    def test_local_stdout_truncated_in_envelope(self, monkeypatch):
        server = _load_isolated_server()
        monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 2048)
        run = mock.Mock(return_value=_completed(returncode=0, stdout="y" * 100_000))
        with (
            mock.patch.object(server, "_is_local_host", return_value=True),
            mock.patch.object(server.subprocess, "run", run),
        ):
            result = server._run_remote("localhost", "chatty-command")
        assert result["output_truncated"] is True
        assert len(result["stdout"].encode()) <= 2048 + 64
        assert result["returncode"] == 0

    def test_ssh_stdout_truncated_in_envelope(self, monkeypatch):
        server = _load_isolated_server()
        monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 2048)
        run = mock.Mock(return_value=_completed(returncode=0, stderr="e" * 50_000))
        with (
            mock.patch.object(server, "_is_local_host", return_value=False),
            mock.patch.object(server, "_ssh_target", return_value="root@hub.aitbc"),
            mock.patch.object(server.subprocess, "run", run),
        ):
            result = server._run_remote("hub.aitbc", "true")
        assert result["output_truncated"] is True
        assert len(result["stderr"].encode()) <= 2048 + 64

    def test_small_output_not_flagged(self, monkeypatch):
        server = _load_isolated_server()
        monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 4096)
        run = mock.Mock(return_value=_completed(returncode=0, stdout="small"))
        with (
            mock.patch.object(server, "_is_local_host", return_value=True),
            mock.patch.object(server.subprocess, "run", run),
        ):
            result = server._run_remote("localhost", "quiet-command")
        assert "output_truncated" not in result
        assert result["stdout"] == "small"

    def test_timeout_partial_output_capped(self, monkeypatch):
        server = _load_isolated_server()
        monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 2048)
        exc = subprocess.TimeoutExpired(cmd="slow", timeout=5, output="o" * 100_000, stderr="s" * 100_000)
        result = server._timeout_result({"host": "h", "target": "local", "mode": "local"}, "slow", 5, exc)
        assert len(result["stdout"].encode()) <= 2048 + 64
        assert len(result["stderr"].encode()) <= 2048 + 64 + 64  # + "timeout after" prefix
        assert result["output_truncated"] is True
