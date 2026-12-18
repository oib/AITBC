"""#4849 (MCP-GEN-HINT-CONFLICT-1): no tool may carry both hint flags.

``read_only_hint`` and ``destructive_hint`` are contradictory annotations —
a consumer that trusts either one is misled when both are set. The generator
(``scripts/dev/generate_mcp_cli_tools.py``) derives the hint from a single
classification source (``classify_command`` -> ``spec["mode"]``) and renders
exactly one of the two per tool; this pin keeps it that way.

Three layers:

* AST scan of every ``mcp-server/*.py`` — no ``@mcp.tool`` decorator may set
  both ``read_only_hint=True`` and ``destructive_hint=True`` (generated and
  hand-written tools alike).
* AST scan of the generated modules — each ``ToolAnnotations`` call mentions
  at most one of the two hint keywords at all, so the generator cannot
  regress to emitting both fields.
* Live registry scan — ``mcp._tool_manager.list_tools()`` must not return a
  tool whose annotations carry both flags (catches annotation merging or
  post-registration mutation the source scan cannot see).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

HINT_FLAGS = ("read_only_hint", "destructive_hint")


def _is_tool_annotations_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Name) and node.func.id == "ToolAnnotations")
        or (isinstance(node.func, ast.Attribute) and node.func.attr == "ToolAnnotations")
    )


def _tool_annotation_calls(path: Path):
    """Yield (function_name, ToolAnnotations call node) for every @mcp.tool."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "tool"):
                continue
            for kw in dec.keywords:
                if kw.arg == "annotations" and _is_tool_annotations_call(kw.value):
                    yield node.name, kw.value


def _hint_values(call: ast.Call) -> dict[str, bool]:
    """Map hint flag name -> literal bool for Constant-valued keywords."""
    out: dict[str, bool] = {}
    for kw in call.keywords:
        if kw.arg in HINT_FLAGS and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool):
            out[kw.arg] = kw.value.value
    return out


def _conflicting_tools(path: Path) -> list[str]:
    conflicts = []
    for fn_name, call in _tool_annotation_calls(path):
        hints = _hint_values(call)
        if hints.get("read_only_hint") is True and hints.get("destructive_hint") is True:
            conflicts.append(fn_name)
    return conflicts


def test_no_decorator_carries_both_hints() -> None:
    offenders = []
    for path in sorted(MCP_SERVER_DIR.glob("*.py")):
        for fn_name in _conflicting_tools(path):
            offenders.append(f"{path.name}::{fn_name}")
    assert not offenders, f"tools annotated both read_only_hint and destructive_hint: {offenders}"


def test_generated_decorators_emit_at_most_one_hint() -> None:
    offenders = []
    for path in sorted(MCP_SERVER_DIR.glob("aitbc_mcp_cli_tools_generated*.py")):
        for fn_name, call in _tool_annotation_calls(path):
            present = {kw.arg for kw in call.keywords if kw.arg in HINT_FLAGS}
            if len(present) > 1:
                offenders.append(f"{path.name}::{fn_name} ({sorted(present)})")
    assert not offenders, f"generated tools mention both hint flags: {offenders}"


def test_live_registry_has_no_hint_conflicts() -> None:
    import aitbc_mcp_server as mcp_server

    tools = list(mcp_server.mcp._tool_manager.list_tools())
    assert tools, "registry scan found no tools — pin would pass vacuously"
    conflicts = [
        t.name
        for t in tools
        if getattr(t, "annotations", None) and t.annotations.read_only_hint is True and t.annotations.destructive_hint is True
    ]
    assert not conflicts, f"registered tools carry both hints: {conflicts}"
