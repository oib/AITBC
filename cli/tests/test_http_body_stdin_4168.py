"""#4168 (AUDIT-MCPS-ZK-PRIVATE-INPUTS-ON-COMMAND-LINE-1):

``aitbc http call --body-stdin`` reads the JSON request body from stdin so a
caller (the MCP server's ``_run_http(body_stdin=True)``) can keep secret
material — e.g. a ZK proof witness — off the remote command line. ``--body``
and ``--body-stdin`` are mutually exclusive.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aitbc_cli.commands import http as http_module
from aitbc_cli.commands.http import call_http


class _EchoHandler(BaseHTTPRequestHandler):
    """Records the request body and answers 200 with it back."""

    last_body: bytes = b""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        type(self).last_body = self.rfile.read(length)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def echo_server():
    _EchoHandler.last_body = b""
    srv = HTTPServer(("127.0.0.1", 0), _EchoHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture
def no_config_key(monkeypatch):
    monkeypatch.setattr(http_module, "get_config", lambda: SimpleNamespace(api_key=None))


def _invoke(args, stdin_text=None):
    return CliRunner().invoke(call_http, args, input=stdin_text)


def test_body_stdin_sends_stdin_json_as_request_body(echo_server, no_config_key):
    payload = '{"private_inputs": {"witness_scalar": "42"}}'
    result = _invoke(
        [
            "coordinator-api",
            "v1/zk/generate",
            "--url",
            echo_server,
            "--method",
            "POST",
            "--body-stdin",
        ],
        stdin_text=payload,
    )
    assert result.exit_code == 0, result.output
    assert _EchoHandler.last_body.decode() == payload


def test_body_and_body_stdin_are_mutually_exclusive(echo_server, no_config_key):
    result = _invoke(
        [
            "coordinator-api",
            "v1/zk/generate",
            "--url",
            echo_server,
            "--method",
            "POST",
            "--body",
            '{"a": 1}',
            "--body-stdin",
        ],
        stdin_text='{"b": 2}',
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_body_stdin_rejects_invalid_json(echo_server, no_config_key):
    result = _invoke(
        [
            "coordinator-api",
            "v1/zk/generate",
            "--url",
            echo_server,
            "--method",
            "POST",
            "--body-stdin",
        ],
        stdin_text="not-json",
    )
    assert result.exit_code != 0
    assert "Invalid --body-stdin JSON" in result.output


def test_body_stdin_rejects_empty_stdin(echo_server, no_config_key):
    result = _invoke(
        [
            "coordinator-api",
            "v1/zk/generate",
            "--url",
            echo_server,
            "--method",
            "POST",
            "--body-stdin",
        ],
        stdin_text="",
    )
    assert result.exit_code != 0
    assert "requires a JSON object" in result.output
