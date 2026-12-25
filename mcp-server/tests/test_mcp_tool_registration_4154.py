"""#4154 pins: every tool-shaped function is a registered MCP tool.

``create_governance_proposal`` answered "Unknown tool" while the private
helper ``_attach_request_signature`` above it carried the ``@mcp.tool``
decorator (#2773) — the proposal tool was unreachable and the helper was
exposed as a destructive-hinted tool. The decorator now sits on the public
function; these pins keep every ``aitbc_mcp_*.py`` module honest: public
functions with the tool signature (``role`` + ``host`` params) must be
registered, and no ``_``-private name may be.
"""

from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

mcp_server._HOSTS_CONFIG = {
    "roles": {"hub": "hub", "customer": "node0", "shop": "node2"},
    "default_host": "hub",
    "ssh_user": "",
}

import aitbc_mcp_governance_tools as governance_tools  # noqa: E402


def _registered_tool_names() -> set[str]:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    return {t.name for t in tools}


def _tool_shaped_functions() -> dict[str, str]:
    """Public functions taking the universal MCP ``role`` + ``host`` params,
    mapped to their module — the shape every registered tool shares."""
    shaped: dict[str, str] = {}
    for module_path in sorted(MCP_SERVER_DIR.glob("aitbc_mcp_*.py")):
        tree = ast.parse(module_path.read_text())
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_"):
                continue
            params = {a.arg for a in node.args.args} | {a.arg for a in node.args.kwonlyargs}
            if {"role", "host"} <= params:
                shaped[node.name] = module_path.name
    return shaped


def test_create_governance_proposal_is_registered():
    assert "create_governance_proposal" in _registered_tool_names()


def test_attach_request_signature_is_not_a_tool():
    names = _registered_tool_names()
    assert "_attach_request_signature" not in names
    assert "attach_request_signature" not in names


def test_create_governance_proposal_tool_executes_dry_run():
    """The registered tool is the real function — a dry run returns the
    gated envelope, not an unknown-tool error."""
    import json

    out = json.loads(
        governance_tools.create_governance_proposal(
            proposal_id="prop-4154",
            proposer_address="0x" + "1" * 40,
            title="pin proposal",
            proposal_type="general",
            role="hub",
        )
    )
    assert out.get("dry_run") is True or "command" in out


def test_every_tool_shaped_function_is_registered():
    names = _registered_tool_names()
    missing = {fn: mod for fn, mod in _tool_shaped_functions().items() if fn not in names}
    assert not missing, f"tool-shaped functions not registered as MCP tools: {missing}"


def test_no_private_name_is_registered():
    names = _registered_tool_names()
    private = [n for n in names if n.startswith("_")]
    assert not private, f"private helpers exposed as MCP tools: {private}"
