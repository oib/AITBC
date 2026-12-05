"""#4160 (AUDIT-MCPS-READ-TOOLS-URL-PARAMETERS-REFUSED-BY-OWN-GATE-1):

Five read tools advertised ``coordinator_url`` / ``node_url`` parameters that
the #2788 read gate refuses (``*-url`` options are mutation-class — silent
credential exfiltration / SSRF guard). Every call answered "options suggest
a mutating operation". The params are removed; retargeting stays available
through the confirm-gated ``run_aitbc_cli``.

Sweep pin: every ``read_only_hint`` tool is invoked with *all* parameters set
to dummy values and must not hit the mutation-option gate — a command is
built (the stubbed executor records it) or the tool returns its own result.
"""

from __future__ import annotations

import inspect
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

_GATE_MARKERS = ("suggest a mutating operation", "read-only tools refuse")

# The five audited tools and the CLI path each must reach.
EXPECTED_CALLS = {
    "get_node_island_info": ("node", "island-info"),
    "aitbc_ai_distribution_stats": ("ai", "distribution-stats"),
    "aitbc_ai_service_list": ("ai", "list"),
    "aitbc_ai_service_service_status": ("ai", "service-status"),
    "aitbc_blockchain_sync_status": ("blockchain", "sync-status"),
}


def _dummy_value(param: inspect.Parameter, tmp_path: Path) -> Any:
    ann = str(param.annotation)
    name = param.name.lower()
    if name == "role":
        return None
    if name == "host":
        return "test-host"
    if "bool" in ann:
        return True
    if "Decimal" in ann:
        return Decimal("1")
    if "int" in ann or "float" in ann:
        return 1
    if "dict" in ann:
        return {}
    if "list" in ann or "tuple" in ann or "set" in ann:
        return []
    if "file" in name or "path" in name or "keyfile" in name or "keystore" in name:
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return str(f)
    return "x"


def _callable_tools() -> dict[str, Any]:
    """Every public callable in the aitbc_mcp* modules, by name."""
    tools: dict[str, Any] = {}
    for mod in list(sys.modules.values()):
        if not getattr(mod, "__name__", "").startswith("aitbc_mcp"):
            continue
        for name, obj in vars(mod).items():
            if name.startswith("_") or not callable(obj):
                continue
            tools.setdefault(name, obj)
    return tools


def _read_registry() -> dict[str, bool]:
    """tool name -> read_only_hint, from the live MCP registry."""
    out: dict[str, bool] = {}
    for t in mcp_server.mcp._tool_manager.list_tools():
        ann = getattr(t, "annotations", None)
        out[t.name] = bool(ann and ann.read_only_hint)
    return out


@pytest.fixture()
def stubbed_exec(monkeypatch):
    """Stub every leaf executor; record (group, subcommand) CLI calls."""
    calls: list[tuple[str, Any]] = []

    def fake_cli(target, group, subcommand, args, options, output_format, timeout, **kw):
        calls.append((str(group), subcommand))
        return '{"stub": true}'

    def fake_http(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"stub": True}

    for mod in list(sys.modules.values()):
        if not getattr(mod, "__name__", "").startswith("aitbc_mcp"):
            continue
        if hasattr(mod, "_run_aitbc_cli"):
            monkeypatch.setattr(mod, "_run_aitbc_cli", fake_cli)
        if hasattr(mod, "_run_http"):
            monkeypatch.setattr(mod, "_run_http", fake_http)
        if hasattr(mod, "_run_remote"):
            monkeypatch.setattr(mod, "_run_remote", fake_http)
    return calls


def _invoke(fn: Any, tmp_path: Path) -> tuple[str, str | None]:
    """Call a tool with every parameter set; return (kind, text)."""
    target_fn = getattr(fn, "__wrapped__", fn)
    sig = inspect.signature(target_fn)
    kwargs = {}
    for pname, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        kwargs[pname] = _dummy_value(param, tmp_path)
    try:
        result = fn(**kwargs)
    # Dummy args can fail leaf validation for reasons unrelated to the gate.
    except Exception as exc:  # noqa: BLE001
        return "raised", f"{type(exc).__name__}: {exc}"
    return "ok", result if isinstance(result, str) else json.dumps(result, default=str)


def test_read_tools_never_hit_mutation_gate(stubbed_exec, tmp_path):
    registry = _read_registry()
    tools = _callable_tools()
    violations: list[str] = []
    checked = 0
    for name, is_read in registry.items():
        if not is_read or name not in tools:
            continue
        checked += 1
        _kind, text = _invoke(tools[name], tmp_path)
        if any(marker in text for marker in _GATE_MARKERS):
            violations.append(f"{name}: {text[:160]}")
    assert checked > 300, f"sanity: expected hundreds of read tools, got {checked}"
    assert not violations, "Read tools refused by their own mutation gate:\n" + "\n".join(violations)


def test_audited_five_build_commands(stubbed_exec, tmp_path):
    tools = _callable_tools()
    for name, (group, leaf) in EXPECTED_CALLS.items():
        assert name in tools, f"audited tool {name} not found"
        before = len(stubbed_exec)
        _kind, text = _invoke(tools[name], tmp_path)
        assert not any(m in text for m in _GATE_MARKERS), f"{name} hit the gate: {text[:160]}"
        # subcommand may be a string leaf or a path ending in the leaf token
        assert any(
            c[0] == group
            and (
                c[1] == leaf
                or (isinstance(c[1], (list, tuple)) and leaf in [str(t) for t in c[1]])
                or (isinstance(c[1], str) and c[1].endswith(leaf))
            )
            for c in stubbed_exec[before:]
        ), f"{name} built no `aitbc {group} …{leaf}` command; calls={stubbed_exec[before:]}"
