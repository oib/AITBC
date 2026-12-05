"""#4178 (AUDIT-MCPS-ETH-TRANSFERS-READ-ONLY-TOOL-APPENDS-TO-A-CALLER-CHOSEN-LOG-FILE-1):

``aitbc_eth_transfers`` was generated as a read-only, closed-world tool, but
``aitbc eth transfers`` appends rows to a JSONL log (default
``~/.aitbc/eth-transfers.jsonl``, parent directories created) and the tool
exposed ``log_path`` — a caller could have the node write to any path the
CLI user can write, with no confirm gate.

Fix: ``("eth", "transfers")`` left ``FORCE_READ_ONLY_PATHS`` — the tool is
now ``destructive_hint`` with ``dry_run``/``confirm`` — and the new
``OPEN_WORLD_HINT_PATHS`` gives it ``open_world_hint=True`` since the
command calls the public Sepolia RPC/explorer.

Sweep pin: every ``read_only_hint`` tool is invoked with all parameters
set; no option map it emits may contain a file-write flag — a read tool
must never hand the CLI a path it will write to.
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
from aitbc_mcp_cli_tools_generated_groups import (  # noqa: E402
    GENERATED_DESTRUCTIVE_AITBC_PATHS,
    GENERATED_READ_ONLY_AITBC_PATHS,
)

# Option spellings that make a CLI leaf write/create a file. ``output`` and
# ``format`` are excluded — they are the global output-format flags, not
# file destinations.
FILE_WRITE_FLAGS = {
    "log",
    "log-path",
    "logfile",
    "output-file",
    "out-file",
    "outfile",
    "destination",
    "dest",
    "save-path",
    "save-file",
    "export-file",
    "export-path",
}


def _dummy_value(param: inspect.Parameter, tmp_path: Path) -> Any:
    ann = str(param.annotation)
    name = param.name.lower()
    if name == "role":
        return None
    if name == "host":
        return "test-host"
    if name.endswith(("url", "urls")):
        # *-url params are refused by the #2788 read gate before the executor
        # runs — leave them unset so the tool reaches the stub and its other
        # options (including any file-write flag) are observable.
        return None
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
    out: dict[str, bool] = {}
    for t in mcp_server.mcp._tool_manager.list_tools():
        ann = getattr(t, "annotations", None)
        out[t.name] = bool(ann and ann.read_only_hint)
    return out


@pytest.fixture()
def stubbed_exec(monkeypatch):
    """Stub every leaf executor; record every emitted option map."""
    calls: list[dict[str, Any]] = []

    def fake_cli(target, group, subcommand, args, options, output_format, timeout, **kw):
        merged: dict[str, Any] = {}
        for mapping in (options, kw.get("group_options"), kw.get("subcommand_options")):
            if mapping:
                merged.update({str(k): v for k, v in mapping.items()})
        calls.append({"group": str(group), "options": merged})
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


def _invoke(fn: Any, tmp_path: Path) -> str:
    target_fn = getattr(fn, "__wrapped__", fn)
    sig = inspect.signature(target_fn)
    kwargs = {
        pname: _dummy_value(param, tmp_path)
        for pname, param in sig.parameters.items()
        if param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    # Dummy args can fail leaf validation for reasons unrelated to the gate.
    try:
        result = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return result if isinstance(result, str) else json.dumps(result, default=str)


def test_read_tools_emit_no_file_write_flags(stubbed_exec, tmp_path):
    registry = _read_registry()
    tools = _callable_tools()
    violations: list[str] = []
    checked = 0
    executed = 0
    for name, is_read in registry.items():
        if not is_read or name not in tools:
            continue
        checked += 1
        before = len(stubbed_exec)
        _invoke(tools[name], tmp_path)
        for call in stubbed_exec[before:]:
            executed += 1
            bad = sorted(set(call["options"]) & FILE_WRITE_FLAGS)
            if bad:
                violations.append(f"{name} ({call['group']}): file-write flags {bad}")
                break
    assert checked > 300, f"sanity: expected hundreds of read tools, got {checked}"
    assert executed > 100, f"sanity: expected executor calls, got {executed}"
    assert not violations, "Read tools emitting file-write options:\n" + "\n".join(violations)


def test_eth_transfers_is_safeguarded_and_open_world():
    assert "eth transfers" not in GENERATED_READ_ONLY_AITBC_PATHS
    assert "eth transfers" in GENERATED_DESTRUCTIVE_AITBC_PATHS

    registry = _read_registry()
    assert registry.get("aitbc_eth_transfers") is False

    tools = _callable_tools()
    fn = tools["aitbc_eth_transfers"]
    sig = inspect.signature(getattr(fn, "__wrapped__", fn))
    assert "dry_run" in sig.parameters and "confirm" in sig.parameters

    for t in mcp_server.mcp._tool_manager.list_tools():
        if t.name == "aitbc_eth_transfers":
            ann = t.annotations
            assert ann is not None
            assert ann.destructive_hint is True
            assert ann.open_world_hint is True
            break
    else:  # pragma: no cover - registry sanity
        raise AssertionError("aitbc_eth_transfers not registered")
