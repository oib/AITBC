"""#4154 (AUDIT-MCPS-RPC-CREATE-GOVERNANCE-PROPOSAL-NOT-REGISTERED-1):
``create_governance_proposal`` shipped without ``@mcp.tool`` while the
private helper ``_attach_request_signature`` carried the decorator instead —
the helper was registered as an MCP tool (with a ``body`` dict param no
caller should see) and the real governance tool was unreachable.

Pure-AST pin on the committed source so it gates the shipped schema.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "aitbc_mcp_rpc_tools.py"


def _tool_decorated(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    out: dict[str, ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            func = deco.func if isinstance(deco, ast.Call) else deco
            if getattr(func, "attr", getattr(func, "id", "")) == "tool":
                out[node.name] = node
    return out


def test_create_governance_proposal_is_registered() -> None:
    tools = _tool_decorated(ast.parse(SRC.read_text()))
    assert "create_governance_proposal" in tools, (
        "create_governance_proposal lost its @mcp.tool decorator — the tool is unregistered (#4154)"
    )


def test_private_signature_helper_is_not_a_tool() -> None:
    tools = _tool_decorated(ast.parse(SRC.read_text()))
    assert "_attach_request_signature" not in tools, (
        "_attach_request_signature is a private helper — registering it exposes a raw body/signature "
        "tool surface callers should never see (#4154)"
    )
