"""#4180 (AUDIT-MCPS-EMPTY-STRING-OPTION-VALUE-SENT-AS-BARE-FLAG-SWALLOWS-THE-NEXT-OPTION-1):

An empty string for any string option of a typed tool was sent as a bare
``--option`` — ``_append_cli_option_tokens`` renders ``value == ""`` like
``None`` — so Click took the *next* option token as the value and silently
rebound or dropped parameters. ``aitbc_account_get(address="",
chain_id="ait-1")`` queried address ``--chain-id=ait-1``. 671 option
instances across 285 generated tools.

``_collect_options`` now skips empty-string values for value options (and
empty elements inside list values); only the ``flags``/``dual_flags`` maps
produce bare flags — that contract is unchanged, and the generic
``_append_cli_option_tokens`` lane keeps its bare-flag rendering for the
hand-built dicts that intentionally emit ``None``.

Sweep pin: every generated tool is invoked with ``""`` in every
string/list parameter and a second option set; no recorded option map may
contain an empty-string value that would render as a bare flag.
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
from aitbc_mcp_cli_helpers import _collect_options  # noqa: E402

EMPTY = ""


def _empty_value(param: inspect.Parameter, tmp_path: Path) -> Any:
    """Dummy value with "" in every string position; other params sane."""
    ann = str(param.annotation)
    name = param.name.lower()
    if name == "role":
        return None
    if name == "host":
        return "test-host"
    if name == "dry_run":
        return True
    if "bool" in ann:
        return False
    if "Decimal" in ann:
        return Decimal("1")
    if "int" in ann or "float" in ann:
        return 1
    if "dict" in ann and "list" not in ann and "str" not in ann:
        return {}
    if "list" in ann or "tuple" in ann or "set" in ann:
        return [EMPTY, "x"]
    if "file" in name or "path" in name or "keyfile" in name or "keystore" in name:
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return str(f)
    return EMPTY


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
    """Stub every leaf executor; record (group, subcommand, args, options)."""
    calls: list[tuple[str, Any, Any, Any]] = []

    def fake_cli(target, group, subcommand, args, options, output_format, timeout, **kw):
        calls.append((str(group), subcommand, list(args or []), dict(options or {})))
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


def _invoke(fn: Any, tmp_path: Path, **overrides: Any) -> str:
    target_fn = getattr(fn, "__wrapped__", fn)
    sig = inspect.signature(target_fn)
    kwargs = {
        pname: _empty_value(param, tmp_path)
        for pname, param in sig.parameters.items()
        if param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    kwargs.update(overrides)
    # Dummy args can fail leaf validation for reasons unrelated to the gate.
    try:
        result = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return result if isinstance(result, str) else json.dumps(result, default=str)


def _generated_read_tools() -> dict[str, Any]:
    """Registered read tools whose implementation is a generated module."""
    registry = _read_registry()
    tools = _callable_tools()
    return {
        name: tools[name]
        for name, is_read in registry.items()
        if is_read and name in tools and getattr(tools[name], "__module__", "").startswith("aitbc_mcp_cli_tools_generated")
    }


def _empty_strings_in(value: Any) -> bool:
    if value == "":
        return True
    if isinstance(value, list):
        return any(v == "" or v is None for v in value)
    return False


def test_generated_read_tools_never_emit_empty_string_options(stubbed_exec, tmp_path):
    tools = _generated_read_tools()
    violations: list[str] = []
    checked = 0
    executed = 0
    for name, fn in tools.items():
        checked += 1
        before = len(stubbed_exec)
        _invoke(fn, tmp_path)
        for _group, _sub, _args, options in stubbed_exec[before:]:
            executed += 1
            bad = [k for k, v in options.items() if _empty_strings_in(v)]
            if bad:
                violations.append(f"{name}: options {bad} carry empty strings -> bare flags")
                break
    assert checked > 150, f"sanity: expected hundreds of generated read tools, got {checked}"
    assert executed > 100, f"sanity: expected executor calls, got {executed}"
    assert not violations, "Empty-string option values would render as bare flags:\n" + "\n".join(violations)


def test_audit_example_account_get(stubbed_exec, tmp_path):
    tools = _callable_tools()
    fn = tools["aitbc_account_get"]
    _invoke(fn, tmp_path, address=EMPTY, chain_id="ait-1")
    assert stubbed_exec, "expected the tool to reach the CLI executor"
    _group, _sub, _args, options = stubbed_exec[-1]
    # Pre-fix this rendered ``--address --chain-id=ait-1`` — Click bound
    # "--chain-id=ait-1" as the address value. Now "" is skipped entirely.
    assert "address" not in options
    assert options.get("chain-id") == "ait-1"


def test_collect_options_empty_string_shapes():
    """Per-shape pins: values skip "", flags keep bare-flag contract."""
    scope = {
        "empty_val": "",
        "none_val": None,
        "real_val": "x",
        "empty_list": [""],
        "mixed_list": ["", "y", None],
        "flag_on": True,
        "flag_off": False,
        "flag_empty": "",
        "dual_true": True,
        "dual_false": False,
        "dual_none": None,
    }
    out = _collect_options(
        scope,
        flags={"flag_on": "on-flag", "flag_off": "off-flag", "flag_empty": "empty-flag"},
        values={
            "empty_val": "empty-val",
            "none_val": "none-val",
            "real_val": "real-val",
            "empty_list": "empty-list",
            "mixed_list": "mixed-list",
        },
        dual_flags={
            "dual_true": ("dpos", "dneg"),
            "dual_false": ("dpos2", "dneg2"),
            "dual_none": ("dpos3", "dneg3"),
        },
    )
    assert "empty-val" not in out
    assert "none-val" not in out
    assert out["real-val"] == "x"
    assert "empty-list" not in out
    assert out["mixed-list"] == ["y"]
    # Bare-flag contract unchanged: truthy flags emit None (bare --flag);
    # falsy "" never emits at all.
    assert out["on-flag"] is None
    assert "off-flag" not in out
    assert "empty-flag" not in out
    assert out["dpos"] is None
    assert "dneg" not in out
    assert out["dneg2"] is None
    assert "dpos2" not in out
    assert "dpos3" not in out and "dneg3" not in out
