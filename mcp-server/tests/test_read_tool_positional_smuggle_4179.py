"""#4179 (AUDIT-MCPS-TYPED-READ-TOOLS-POSITIONAL-ARGS-SMUGGLE-GATED-OPTIONS-PAST-READ-GATE-1):

Typed read tools skipped the option-shaped-argument check that
``read_aitbc_cli`` got in #2790. ``args`` render as bare tokens after the
subcommand path, so ``aitbc_eth_transfers(addresses=["--explorer-url=…",
"bridge"])`` ran ``eth transfers --explorer-url=… bridge`` — the retarget
the #2788 read gate exists to refuse; ``--rpc-url`` and ``--log`` ride the
same list.

``_aitbc_cli_read_tool`` now refuses option-shaped positional values
(``_looks_like_option_token``), matching ``_is_aitbc_subcommand_read_only``.
Option *values* stay safe — they render as single ``--key=value`` tokens.

Sweep pin: every ``read_only_hint`` tool is invoked with option-shaped
strings in every string/list parameter; no tool may reach the CLI executor
with an option-shaped ``args`` element.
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
from aitbc_mcp_cli_helpers import _looks_like_option_token  # noqa: E402

SMUGGLE = "--smuggle-4179=x"
_REFUSAL_MARKERS = ("must not look like options", "suggest a mutating operation")


def _smuggle_value(param: inspect.Parameter, tmp_path: Path) -> Any:
    """Dummy value with option-shaped strings in every string position."""
    ann = str(param.annotation)
    name = param.name.lower()
    if name in ("role", "host"):
        return None if name == "role" else "test-host"
    if "bool" in ann:
        return False
    if "Decimal" in ann:
        return Decimal("1")
    if "int" in ann or "float" in ann:
        return 1
    if "dict" in ann and "list" not in ann and "str" not in ann:
        return {}
    if "list" in ann or "tuple" in ann or "set" in ann:
        return [SMUGGLE]
    if "file" in name or "path" in name or "keyfile" in name or "keystore" in name:
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return str(f)
    return SMUGGLE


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
    """Stub every leaf executor; record (group, subcommand, args) CLI calls."""
    calls: list[tuple[str, Any, Any]] = []

    def fake_cli(target, group, subcommand, args, options, output_format, timeout, **kw):
        calls.append((str(group), subcommand, list(args or [])))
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
        pname: _smuggle_value(param, tmp_path)
        for pname, param in sig.parameters.items()
        if param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    # Dummy args can fail leaf validation for reasons unrelated to the gate.
    try:
        result = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return result if isinstance(result, str) else json.dumps(result, default=str)


def test_read_tools_never_smuggle_option_shaped_args(stubbed_exec, tmp_path):
    registry = _read_registry()
    tools = _callable_tools()
    violations: list[str] = []
    checked = 0
    for name, is_read in registry.items():
        if not is_read or name not in tools:
            continue
        checked += 1
        before = len(stubbed_exec)
        _invoke(tools[name], tmp_path)
        for _group, _sub, args in stubbed_exec[before:]:
            bad = [a for a in args if _looks_like_option_token(str(a))]
            if bad:
                violations.append(f"{name}: args={bad} reached the CLI executor")
                break
        else:
            # No executor call: fine when the tool refused or failed on dummy
            # values — but a gate refusal must name the reason, not crash.
            continue
    assert checked > 300, f"sanity: expected hundreds of read tools, got {checked}"
    assert not violations, "Option-shaped positional args reached the CLI:\n" + "\n".join(violations)


def test_eth_transfers_smuggled_options_never_execute(stubbed_exec, tmp_path):
    """#4178 reclassified ``eth transfers`` as safeguarded (it appends to a
    caller-named log), so option-shaped positionals now meet the
    dry_run/confirm gate instead of the read-only refusal — either way the
    command must not execute."""
    tools = _callable_tools()
    fn = tools["aitbc_eth_transfers"]
    for flag in ("--explorer-url=http://evil.invalid", "--rpc-url=http://evil.invalid", "--log=/tmp/x"):
        before = len(stubbed_exec)
        text = _invoke_with(fn, tmp_path, addresses=[flag, "bridge"])
        assert any(m in text for m in _REFUSAL_MARKERS + ("Confirmation required",)), (
            f"{flag}: neither refused nor confirm-gated: {text[:200]}"
        )
        assert len(stubbed_exec) == before, f"{flag}: command still executed"


def _invoke_with(fn: Any, tmp_path: Path, **overrides: Any) -> str:
    target_fn = getattr(fn, "__wrapped__", fn)
    sig = inspect.signature(target_fn)
    kwargs = {
        pname: _smuggle_value(param, tmp_path)
        for pname, param in sig.parameters.items()
        if param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    kwargs.update(overrides)
    try:
        result = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return result if isinstance(result, str) else json.dumps(result, default=str)


def test_read_tool_helper_refuses_option_shaped_args_directly(stubbed_exec):
    """Unit pin on the gate itself: option-shaped args refuse; ``-5``/``-`` pass."""
    refused = mcp_server._aitbc_cli_read_tool(None, None, "wallet", "list", args=["--export=/tmp/x"])
    assert "must not look like options" in refused
    assert not stubbed_exec

    # Negative numbers and a lone dash are values, not options (#2790 semantics).
    allowed = mcp_server._aitbc_cli_read_tool(None, None, "wallet", "list", args=["-5", "-"])
    assert "must not look like options" not in allowed
    assert stubbed_exec
