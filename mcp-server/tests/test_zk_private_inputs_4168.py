"""#4168 (AUDIT-MCPS-ZK-PRIVATE-INPUTS-ON-COMMAND-LINE-1):

``generate_zk_proof`` accepted ``private_inputs`` — the Groth16 proof
witness — as a plain dict argument. The value landed in the MCP transcript,
the client log and the remote ``aitbc http call --body`` command line, and
the MCP-SECRETS-1 name gate did not recognise witness-style names.

The tool now takes ``private_inputs_file`` (a JSON object under
``AITBC_MCP_SECRETS_DIR``, read via the #2793/#4155 secret-file guard), the
generator's ``SECRET_VALUE_RE`` covers ``private_input``/``witness`` names,
and the request body is sent with ``--body-stdin`` so it never appears on
the remote command line. CLI-side ``--body-stdin`` is pinned in
``cli/tests/test_http_body_stdin_4168.py``.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from unittest import mock

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402
import aitbc_mcp_zk_tools as zk_tools  # noqa: E402
import ast as _ast
import re as _re

_gen_path = MCP_SERVER_DIR.parent / "scripts" / "dev" / "generate_mcp_cli_tools.py"
_tree = _ast.parse(_gen_path.read_text())
_pattern = None
_suffixes: tuple = ()
for _node in _tree.body:
    if isinstance(_node, _ast.Assign):
        for _t in _node.targets:
            if isinstance(_t, _ast.Name) and _t.id == "SECRET_VALUE_RE":
                _pattern = _ast.literal_eval(_node.value.args[0])
            if isinstance(_t, _ast.Name) and _t.id == "SECRET_PATH_SUFFIXES":
                _suffixes = _ast.literal_eval(_node.value)
_SECRET_RE = _re.compile(_pattern)


def _is_secret_param(name: str) -> bool:
    return not name.endswith(tuple(_suffixes)) and _SECRET_RE.search(name) is not None


def test_generate_zk_proof_has_no_plain_private_inputs_param():
    params = inspect.signature(zk_tools.generate_zk_proof).parameters
    assert "private_inputs" not in params
    assert "private_inputs_file" in params


def test_secret_gate_decides_witness_style_names():
    """The MCP-SECRETS-1 name gate now covers witness material on purpose."""
    assert _is_secret_param("private_inputs") is True
    assert _is_secret_param("private_input") is True
    assert _is_secret_param("witness") is True
    # File-path forms stay exempt — the content never becomes an argument.
    assert _is_secret_param("private_inputs_file") is False
    assert _is_secret_param("witness_file") is False


def _drive_generate(monkeypatch, file_return):
    http_spy = mock.Mock(return_value={"ok": True})
    read_spy = mock.Mock(return_value=file_return)
    monkeypatch.setattr(zk_tools, "_read_secret_file", read_spy)
    monkeypatch.setattr(zk_tools, "_run_http", http_spy)
    out = zk_tools.generate_zk_proof(
        circuit_name="receipt_model",
        inputs={"public": 1},
        private_inputs_file="/secrets/witness.json",
        host="test-host",
    )
    return json.loads(out), http_spy, read_spy


def test_private_inputs_file_content_reaches_body(monkeypatch):
    out, http_spy, read_spy = _drive_generate(monkeypatch, ('{"witness_scalar": "42"}', None))
    read_spy.assert_called_once_with("/secrets/witness.json")
    assert http_spy.call_count == 1
    call = http_spy.call_args
    body = call.args[5] if len(call.args) > 5 else call.kwargs.get("body")
    assert body["private_inputs"] == {"witness_scalar": "42"}
    assert call.kwargs.get("body_stdin") is True


def test_private_inputs_file_read_error_is_returned(monkeypatch):
    out, http_spy, _ = _drive_generate(monkeypatch, (None, "refusing to read secret file"))
    assert "refusing to read secret file" in out["error"]
    http_spy.assert_not_called()


def test_private_inputs_file_invalid_json_is_refused(monkeypatch):
    out, http_spy, _ = _drive_generate(monkeypatch, ("not-json", None))
    assert "not valid JSON" in out["error"]
    http_spy.assert_not_called()


def test_private_inputs_file_non_object_is_refused(monkeypatch):
    out, http_spy, _ = _drive_generate(monkeypatch, ("[1, 2]", None))
    assert "JSON object" in out["error"]
    http_spy.assert_not_called()


def test_generate_without_private_inputs_still_works(monkeypatch):
    http_spy = mock.Mock(return_value={"ok": True})
    monkeypatch.setattr(zk_tools, "_run_http", http_spy)
    zk_tools.generate_zk_proof(
        circuit_name="receipt_public",
        inputs={"a": 1},
        host="test-host",
    )
    call = http_spy.call_args
    body = call.args[5] if len(call.args) > 5 else call.kwargs.get("body")
    assert "private_inputs" not in body
    # The whole request still rides stdin — the body may carry witness data
    # on other circuits and the channel must not depend on the caller.
    assert call.kwargs.get("body_stdin") is True


class TestRunHttpBodyStdin:
    def test_body_goes_over_stdin_not_argv(self, monkeypatch):
        spy = mock.Mock(return_value={"ok": True})
        monkeypatch.setattr(mcp_server, "_run_aitbc_cli", spy)
        body = {"private_inputs": {"witness_scalar": "42"}}
        mcp_server._run_http(
            "hub",
            "coordinator-api",
            "v1/zk/generate",
            "POST",
            None,
            body,
            60,
            auth="miner",
            body_stdin=True,
        )
        options = spy.call_args.args[4]
        assert options["body-stdin"] is None
        assert "body" not in options
        assert json.loads(spy.call_args.kwargs["stdin_text"]) == body

    def test_default_body_still_uses_argv(self, monkeypatch):
        spy = mock.Mock(return_value={"ok": True})
        monkeypatch.setattr(mcp_server, "_run_aitbc_cli", spy)
        body = {"job_id": "j1"}
        mcp_server._run_http("hub", "coordinator-api", "v1/zk/verify", "POST", None, body, 60)
        options = spy.call_args.args[4]
        assert options["body"] == json.dumps(body)
        assert "body-stdin" not in options
        assert spy.call_args.kwargs.get("stdin_text") is None
