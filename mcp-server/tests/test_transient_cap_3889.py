"""#3889 MEM-MCP-TRANSIENT-CAP-1: bound the transient subprocess buffer.

#3860 capped the *retained* envelope but ``subprocess.run(capture_output=True)``
still buffered a child's entire stdout/stderr in the MCP server's heap before
the cap applied — a runaway remote command could spike RSS without limit.
``_run_captured`` now redirects both streams to unlinked temp files and reads
back only a bounded head+tail; ``_cap_output`` remains the second layer.

These pins run real subprocesses (the mock-based suite cannot observe the
buffering path) plus unit checks on ``_read_capped``. The server module is
loaded under a private name — sibling test modules patch the shared
``aitbc_mcp_server._run_remote`` at import time.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

MCP_SERVER = Path(__file__).resolve().parents[1] / "aitbc_mcp_server.py"


def _load_server():
    spec = importlib.util.spec_from_file_location("aitbc_mcp_server_3889", MCP_SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def server():
    return _load_server()


def _read_kwargs() -> dict:
    return {"timeout": 60, "shell": False, "env": None, "cwd": None, "stdin": subprocess.DEVNULL}


def test_read_capped_under_limit_passthrough(tmp_path) -> None:
    server = _load_server()
    f = tmp_path / "out.bin"
    f.write_bytes(b"hello")
    with f.open("rb") as fh:
        text, truncated = server._read_capped(fh, max_bytes=1024)
    assert text == "hello"
    assert truncated is False


def test_read_capped_over_limit_keeps_head_and_tail(tmp_path) -> None:
    server = _load_server()
    payload = b"A" * 600 + b"MIDDLE" + b"B" * 600
    f = tmp_path / "out.bin"
    f.write_bytes(payload)
    with f.open("rb") as fh:
        text, truncated = server._read_capped(fh, max_bytes=256)
    assert truncated is True
    assert "MIDDLE" not in text
    assert text.startswith("A" * 100)
    assert text.endswith("B" * 100)
    assert server._OUTPUT_TRUNCATION_MARKER.decode() in text


def test_run_captured_small_output_untruncated() -> None:
    server = _load_server()
    res, truncated = server._run_captured([sys.executable, "-c", "print('hi')"], _read_kwargs())
    assert res.returncode == 0
    assert res.stdout.strip() == "hi"
    assert truncated is False


def test_run_captured_large_output_bounded_and_flagged(monkeypatch) -> None:
    server = _load_server()
    monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 4096)
    res, truncated = server._run_captured(
        [sys.executable, "-c", "import sys; sys.stdout.write('y' * 2_000_000)"], _read_kwargs()
    )
    assert res.returncode == 0
    assert truncated is True
    # The retained text is capped at the limit (marker included in budget).
    assert len(res.stdout.encode()) <= 4096 + 64
    assert "...[output truncated]..." in res.stdout


def test_run_remote_envelope_flags_truncation(monkeypatch) -> None:
    """End-to-end: _run_remote on localhost surfaces output_truncated."""
    server = _load_server()
    monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 4096)
    monkeypatch.setattr(server, "_is_local_host", lambda host: True)
    command = f"{sys.executable} -c \"import sys; sys.stdout.write('y' * 2_000_000)\""
    result = server._run_remote("localhost", command, timeout=60)
    assert result["returncode"] == 0
    assert result["output_truncated"] is True
    assert len(result["stdout"].encode()) <= 4096 + 64
    assert result["ok"] is True


def test_run_remote_timeout_keeps_capped_partial(monkeypatch) -> None:
    """Timeout path: partial output survives (SM-09) and is capped."""
    server = _load_server()
    monkeypatch.setattr(server, "COMMAND_OUTPUT_MAX_BYTES", 2048)
    monkeypatch.setattr(server, "_is_local_host", lambda host: True)
    command = f"{sys.executable} -c \"import sys,time; sys.stdout.write('o' * 100_000); sys.stdout.flush(); time.sleep(30)\""
    result = server._run_remote("localhost", command, timeout=2)
    assert result["timed_out"] is True
    assert result["returncode"] == -1
    assert result["output_truncated"] is True
    assert "timeout after 2s" in result["stderr"]
    # Partial stdout survived, capped.
    assert "o" * 100 in result["stdout"]
    assert len(result["stdout"].encode()) <= 2048 + 64
