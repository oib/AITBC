"""Parity test: generated MCP CLI tool schemas vs the aitbc Click command tree.

For every leaf command the generator wraps (``--mode all --split-by-group``),
the committed ``mcp-server/aitbc_mcp_cli_tools_generated*.py`` modules must
expose a tool whose option forwarding covers every non-excluded CLI flag —
including the *negative* spelling of dual ``--x``/``--no-x`` flag pairs — and
must not forward a flag the command does not declare (leaf or hoisted
top-level group option).

The generated sources are parsed with ``ast`` so the test gates the shipped
schemas, not just the generator's in-memory spec. Exclusion policy
(password/secret skips, path-scoped skips, hidden options, --format/--output
dedup) is taken from the generator module so an intentional skip never fails
here — the test only fails on *unexplained* drift.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from typing import Any
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_SERVER_DIR = REPO_ROOT / "mcp-server"
GENERATOR_PATH = REPO_ROOT / "scripts" / "dev" / "generate_mcp_cli_tools.py"

sys.path.insert(0, str(REPO_ROOT / "cli"))

import click  # noqa: E402


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_mcp_cli_tools", GENERATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen = _load_generator()

RESERVED_PARAMS = {"role", "host", "timeout", "dry_run", "confirm"}


def _literal_map(node: ast.AST) -> dict[str, object]:
    """Evaluate a ``{str: str}`` or ``{str: (str, str)}`` dict literal."""
    if not isinstance(node, ast.Dict):
        return {}
    out: dict[str, object] = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if not isinstance(key, ast.Constant):
            continue
        if isinstance(value, ast.Constant):
            out[str(key.value)] = value.value
        elif isinstance(value, ast.Tuple) and all(isinstance(e, ast.Constant) for e in value.elts):
            out[str(key.value)] = tuple(e.value for e in value.elts)
        elif isinstance(value, ast.Dict):
            # nested literal maps — the #5235 choice_flags shape {param: {value: flag}}
            out[str(key.value)] = _literal_map(value)
    return out


def _collect_keyword_emissions(kw: ast.keyword, emitted: set[str], neg_emitted: set[str]) -> None:
    """Classify one ``_collect_options`` keyword into the emission sets (extracted, c901)."""
    if kw.arg in ("flags", "values"):
        emitted.update(str(v) for v in _literal_map(kw.value).values())
    elif kw.arg == "dual_flags":
        for pair in _literal_map(kw.value).values():
            if isinstance(pair, tuple):
                emitted.add(str(pair[0]))
                neg_emitted.add(str(pair[1]))
    elif kw.arg == "choice_flags":
        # #5235: a merged same-name switch pair forwards each member's
        # spelling through the choice — the bare chosen flag IS the
        # emission, so every spelling in the inner maps is reachable.
        for sub in _literal_map(kw.value).values():
            if isinstance(sub, dict):
                emitted.update(str(v) for v in sub.values())


def _function_emissions(node: ast.FunctionDef) -> tuple[set[str], set[str]]:
    """Walk one generated function body; return (flags, neg-flags) emitted."""
    emitted: set[str] = set()
    neg_emitted: set[str] = set()
    for stmt in ast.walk(node):
        if not (isinstance(stmt, ast.Call) and getattr(stmt.func, "id", "") == "_collect_options"):
            continue
        for kw in stmt.keywords:
            _collect_keyword_emissions(kw, emitted, neg_emitted)
    return emitted, neg_emitted


def _emitted_tools() -> dict[str, dict[str, object]]:
    """Parse every generated module; return func-name -> emitted flag data."""
    tools: dict[str, dict[str, object]] = {}
    for path in sorted(MCP_SERVER_DIR.glob("aitbc_mcp_cli_tools_generated*.py")):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            emitted, neg_emitted = _function_emissions(node)
            tools[node.name] = {
                "params": [a.arg for a in node.args.args],
                "flags": emitted,
                "neg_flags": neg_emitted,
            }
    return tools


def _secondary_name(param: click.Option) -> str | None:
    secondary = [o.lstrip("-") for o in (param.secondary_opts or []) if o.startswith("--")]
    return secondary[0] if secondary else None


def _real_flag_names(param: click.Option) -> set[str]:
    return {o.lstrip("-") for o in list(param.opts) + list(param.secondary_opts or []) if o.startswith("--")}


def _leaf_expected(gen, path, cmd, path_skips, chosen):
    """Walk the leaf command's params; return (expected, leaf_flags, real)."""
    expected: dict[str, str | None] = {}
    leaf_flags: set[str] = set()
    real: set[str] = set()
    is_read_only = gen.classify_command(path) == "read_only"
    choice_members = {id(m) for members in gen._choice_flag_sets(cmd).values() for m in members}
    for param in cmd.params:
        if not isinstance(param, click.Option):
            continue
        real.update(_real_flag_names(param))
        if chosen.get(param.name or "") is not param and id(param) not in choice_members:
            # every member of a same-name switch pair is a real CLI spelling and
            # must stay reachable (#5235) — the format-twins dedupe is for twins,
            # not for choice pairs
            continue
        if (param.name or "").replace("-", "_") in path_skips:
            continue
        if gen.is_excluded_option(param):
            continue
        flag = gen.get_flag_name(param)
        if flag:
            # #4160: url-retarget options are dead on read leaves — the #2788
            # gate refuses them, so the generator excludes them there.
            if is_read_only and gen.is_url_retarget_flag(flag):
                continue
            leaf_flags.add(flag)
            expected[flag] = _secondary_name(param)
    return expected, leaf_flags, real


def _group_expected(gen, path, leaf_flags):
    """Walk the top group's hoisted params; return (expected, real)."""
    expected: dict[str, str | None] = {}
    real: set[str] = set()
    is_read_only = gen.classify_command(path) == "read_only"
    top_group = gen.cli.commands.get(path[0]) if len(path) >= 2 else None
    if not isinstance(top_group, click.Group):
        return expected, real
    for param in top_group.params:
        if not isinstance(param, click.Option):
            continue
        real.update(_real_flag_names(param))
        flag = gen.get_flag_name(param)
        if not flag or flag in leaf_flags or gen.is_excluded_option(param):
            continue
        if is_read_only and gen.is_url_retarget_flag(flag):
            continue
        expected[flag] = _secondary_name(param)
    return expected, real


def _expected_flags(gen, path: tuple[str, ...], cmd: click.Command):
    """Compute expected (flag, neg-flag) coverage straight from Click params."""
    path_skips = gen.SKIP_OPTIONS_BY_PATH.get(path, frozenset())
    chosen = gen._choose_format_options(cmd)
    expected, leaf_flags, real = _leaf_expected(gen, path, cmd, path_skips, chosen)
    g_expected, g_real = _group_expected(gen, path, leaf_flags)
    expected.update(g_expected)
    real.update(g_real)
    return expected, real


def _leaf_commands():
    for result in gen.walk_commands(gen.cli):
        path = tuple(result["path"])
        if not path or isinstance(result["command"], click.Group):
            continue
        yield path, result["command"]


_dropped_required_cache: dict[tuple[str, ...], bool] = {}


def _dropped_required(path: tuple[str, ...], cmd: click.Command) -> bool:
    """#4177: commands whose required CLI params the generator drops are not
    emitted — the parity sweep must skip them like FORCE_SKIP_PATHS."""
    if path not in _dropped_required_cache:
        _dropped_required_cache[path] = bool(gen.parse_command(cmd, path)["dropped_required"])
    return _dropped_required_cache[path]


def test_all_cli_options_reachable_in_generated_tools():
    """Every non-excluded CLI flag must be forwarded by its generated tool."""
    tools = _emitted_tools()
    existing = gen.existing_tool_names()
    failures: list[str] = []
    covered = 0
    for path, cmd in _leaf_commands():
        if gen._is_force_skipped(path) or gen.path_to_func_name(path) in existing or _dropped_required(path, cmd):
            continue
        tool = tools.get(gen.path_to_func_name(path))
        if tool is None:
            failures.append(f"missing tool for `aitbc {' '.join(path)}`")
            continue
        expected, _real = _expected_flags(gen, path, cmd)
        for flag, neg in expected.items():
            if flag not in tool["flags"]:
                failures.append(f"aitbc {' '.join(path)}: --{flag} not forwarded by {gen.path_to_func_name(path)}")
            elif neg is not None and neg not in tool["neg_flags"]:
                failures.append(
                    f"aitbc {' '.join(path)}: --{neg} (negative of --{flag}) unreachable in {gen.path_to_func_name(path)}"
                )
        covered += 1
    assert covered > 400, "sanity: the parity sweep should cover hundreds of tools"
    assert not failures, "CLI options missing from generated MCP tool schemas:\n" + "\n".join(failures)


def test_generated_tools_forward_only_real_flags():
    """No generated tool may emit a flag the command does not declare."""
    tools = _emitted_tools()
    existing = gen.existing_tool_names()
    failures: list[str] = []
    for path, cmd in _leaf_commands():
        if gen._is_force_skipped(path) or gen.path_to_func_name(path) in existing:
            continue
        tool = tools.get(gen.path_to_func_name(path))
        if tool is None:
            continue
        _expected, real = _expected_flags(gen, path, cmd)
        for flag in tool["flags"] | tool["neg_flags"]:
            if flag not in real:
                failures.append(f"{gen.path_to_func_name(path)} emits --{flag} but `aitbc {' '.join(path)}` has no such flag")
    assert not failures, "Generated MCP tools emit flags the CLI does not declare:\n" + "\n".join(failures)


# ---------------------------------------------------------------------------
# Hand-maintained module: aitbc_mcp_cli_tools.py
#
# The hand file wraps calls differently from the generated modules: instead of
# ``_collect_options`` it passes ``(role, host, group, subcommand, args,
# options, ...)`` positionally to ``_aitbc_cli_read_tool`` /
# ``_run_aitbc_cli_write`` and builds option dicts via literals and
# ``options["flag"] = ...`` assignments.  The checks below parse the same
# literals and validate them against the Click tree: every emitted
# (group, subcommand) path must resolve to a real command, and every forwarded
# flag name must be a real option on the leaf (``options`` /
# ``subcommand_options``) or on the first-level group (``group_options``).
# ---------------------------------------------------------------------------

HAND_PATH = MCP_SERVER_DIR / "aitbc_mcp_cli_tools.py"
# Every hand-maintained wrapper module the audit sweeps must cover — the
# market module wraps the same helpers but lives outside HAND_PATH (#4157).
HAND_PATHS = (
    HAND_PATH,
    MCP_SERVER_DIR / "aitbc_mcp_cli_tools_market.py",
)
HAND_WRAPPERS = {"_aitbc_cli_read_tool", "_run_aitbc_cli_write"}
_OPTION_DICT_NAMES = {"options", "group_options", "subcommand_options"}


def _str_constant(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _token_list(node: ast.AST | None) -> list[str] | None:
    """Literal ``str`` / ``list[str]`` / ``None`` → token list; else None."""
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return []
    s = _str_constant(node)
    if s is not None:
        import shlex

        return shlex.split(s)
    if isinstance(node, (ast.List, ast.Tuple)):
        out: list[str] = []
        for elt in node.elts:
            v = _str_constant(elt)
            if v is None:
                return None
            out.append(v)
        return out
    return None


def _dict_keys(node: ast.AST) -> set[str]:
    """Constant string keys of a dict literal."""
    if not isinstance(node, ast.Dict):
        return set()
    keys: set[str] = set()
    for k in node.keys:
        v = _str_constant(k)
        if v is not None:
            keys.add(v)
    return keys


def _call_arg(call: ast.Call, index: int, name: str) -> ast.AST | None:
    """Positional-or-keyword argument of a call, keyword wins."""
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    if len(call.args) > index:
        return call.args[index]
    return None


def _func_option_literals(node: ast.FunctionDef) -> dict[str, set[str]]:
    """All flag names each option-dict variable can carry in one function.

    Collects keys from ``X = {...}`` / ``X: t = {...}`` assignments and
    ``X["flag"] = ...`` subscript writes for X in _OPTION_DICT_NAMES.  A key
    set to ``None``/``True`` renders as a bare ``--flag``; any other value as
    ``--flag=value`` — both are forwarded flags either way.
    """
    keys: dict[str, set[str]] = {name: set() for name in _OPTION_DICT_NAMES}
    for stmt in ast.walk(node):
        if isinstance(stmt, ast.Assign):
            if isinstance(stmt.value, ast.Dict):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name) and tgt.id in keys:
                        keys[tgt.id] |= _dict_keys(stmt.value)
            for tgt in stmt.targets:
                if (
                    isinstance(tgt, ast.Subscript)
                    and isinstance(tgt.value, ast.Name)
                    and tgt.value.id in keys
                    and isinstance(tgt.slice, ast.Constant)
                ):
                    keys[tgt.value.id].add(str(tgt.slice.value))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.value, ast.Dict):
            if isinstance(stmt.target, ast.Name) and stmt.target.id in keys:
                keys[stmt.target.id] |= _dict_keys(stmt.value)
    return keys


def _literal_arg_count(node: ast.AST | None) -> int | None:
    """Element count of a literal ``args`` list, else None when dynamic."""
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return 0
    if isinstance(node, (ast.List, ast.Tuple)):
        return len(node.elts)
    return None


def _option_kind(value: ast.AST) -> str:
    """How an option-dict value renders: ``bare`` flag, ``valued``, or ``dynamic``."""
    if isinstance(value, ast.Constant):
        return "bare" if value.value is None or value.value == "" else "valued"
    return "dynamic"


def _record_option_kinds(
    kinds: dict[str, dict[str, str]],
    targets: list[ast.AST],
    value: ast.AST,
) -> None:
    """Record render kinds for one assignment's targets."""
    if isinstance(value, ast.Dict):
        for tgt in targets:
            if isinstance(tgt, ast.Name) and tgt.id in kinds:
                for k, v in zip(value.keys, value.values, strict=True):
                    ks = _str_constant(k)
                    if ks is not None:
                        kinds[tgt.id][ks] = _option_kind(v)
    for tgt in targets:
        if (
            isinstance(tgt, ast.Subscript)
            and isinstance(tgt.value, ast.Name)
            and tgt.value.id in kinds
            and isinstance(tgt.slice, ast.Constant)
        ):
            kinds[tgt.value.id][str(tgt.slice.value)] = _option_kind(value)


def _func_option_value_kinds(node: ast.FunctionDef) -> dict[str, dict[str, str]]:
    """Statically-known render kind per (option-dict var, flag) in one function.

    Parallel to :func:`_func_option_literals` — collects ``"bare"`` (``None``/
    ``""`` → bare ``--flag``), ``"valued"`` (any other constant →
    ``--flag=value``) and ``"dynamic"`` (non-constant expression) for dict
    literals and ``X["flag"] = ...`` subscript writes.
    """
    kinds: dict[str, dict[str, str]] = {name: {} for name in _OPTION_DICT_NAMES}
    for stmt in ast.walk(node):
        if isinstance(stmt, ast.Assign):
            targets, value = list(stmt.targets), stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        _record_option_kinds(kinds, targets, value)
    return kinds


def _dict_option_kinds(node_value: ast.AST | None) -> dict[str, str]:
    """Render kinds for an inline option-dict literal."""
    if not isinstance(node_value, ast.Dict):
        return {}
    return {
        str(k.value): _option_kind(v)
        for k, v in zip(node_value.keys, node_value.values, strict=True)
        if isinstance(k, ast.Constant)
    }


def _emission_record(
    stmt: ast.Call,
    func_node: ast.FunctionDef,
    hand_path: Path,
    var_keys: dict[str, set[str]],
    var_kinds: dict[str, dict[str, str]],
) -> dict[str, Any] | None:
    """Build one emission record for a literal wrapper call, or None."""
    group = _str_constant(_call_arg(stmt, 2, "group"))
    if group is None:
        return None  # non-literal group (helper internals) — nothing to check

    def keys_for(node_value: ast.AST | None) -> set[str]:
        if isinstance(node_value, ast.Dict):
            return _dict_keys(node_value)
        if isinstance(node_value, ast.Name):
            return var_keys.get(node_value.id, set())
        return set()

    def kinds_for(node_value: ast.AST | None) -> dict[str, str]:
        if isinstance(node_value, ast.Dict):
            return _dict_option_kinds(node_value)
        if isinstance(node_value, ast.Name):
            return dict(var_kinds.get(node_value.id, {}))
        return {}

    # ``options`` is the only positional dict (index 5); group_options /
    # subcommand_options are keyword-only in both helpers.
    leaf_flags = keys_for(_call_arg(stmt, 5, "options")) | keys_for(_call_arg(stmt, 99, "subcommand_options"))
    group_flags = keys_for(_call_arg(stmt, 99, "group_options"))
    leaf_kinds = kinds_for(_call_arg(stmt, 5, "options")) | kinds_for(_call_arg(stmt, 99, "subcommand_options"))
    group_kinds = kinds_for(_call_arg(stmt, 99, "group_options"))
    return {
        "tool": func_node.name,
        "file": hand_path.name,
        "group": group,
        "sub_tokens": _token_list(_call_arg(stmt, 3, "subcommand")),
        "arg_tokens": _token_list(_call_arg(stmt, 4, "args")),
        "arg_count": _literal_arg_count(_call_arg(stmt, 4, "args")),
        "leaf_flags": leaf_flags,
        "group_flags": group_flags,
        "leaf_kinds": leaf_kinds,
        "group_kinds": group_kinds,
    }


def _hand_emissions() -> list[dict[str, Any]]:
    """Parse the hand files; one record per literal ``aitbc`` wrapper call."""
    out: list[dict[str, Any]] = []
    for hand_path in HAND_PATHS:
        tree = ast.parse(hand_path.read_text())
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            var_keys = _func_option_literals(node)
            var_kinds = _func_option_value_kinds(node)
            for stmt in ast.walk(node):
                if not (isinstance(stmt, ast.Call) and getattr(stmt.func, "id", "") in HAND_WRAPPERS):
                    continue
                record = _emission_record(stmt, node, hand_path, var_keys, var_kinds)
                if record is not None:
                    out.append(record)
    return out


def _resolve_leaf(group: str, tokens: list[str] | None) -> tuple[click.Command | None, str | None]:
    """Walk ``aitbc <group> <tokens...>`` down the Click tree.

    Returns (command, error): command is the deepest resolvable node (a leaf
    unless tokens ran out on a group).  Literal leading ``args`` tokens can
    continue the path because Click consumes them as subcommand names.
    """
    if tokens is None:
        return None, f"non-literal subcommand under group {group!r}"
    top = gen.cli.commands.get(group)
    if top is None:
        return None, f"unknown aitbc group {group!r}"
    node: click.Command = top
    for tok in tokens:
        if not isinstance(node, click.Group):
            break
        nxt = node.commands.get(tok)
        if nxt is None:
            break
        node = nxt
    return node, None


def _real_flags(cmd: click.Command) -> set[str]:
    return {n for p in cmd.params if isinstance(p, click.Option) for n in _real_flag_names(p)}


def test_hand_written_tools_resolve_to_click_commands():
    """Every literal (group, subcommand) in aitbc_mcp_cli_tools.py must resolve."""
    emissions = _hand_emissions()
    assert len(emissions) > 40, "sanity: the hand file wraps dozens of CLI calls"
    failures: list[str] = []
    for e in emissions:
        tokens = list(e["sub_tokens"] or []) + list(e["arg_tokens"] or [])
        cmd, err = _resolve_leaf(e["group"], tokens)
        path = f"aitbc {e['group']} {' '.join(tokens)}".rstrip()
        if err:
            failures.append(f"{e['file']}:{e['tool']}: {err} ({path})")
        elif cmd is None or isinstance(cmd, click.Group):
            failures.append(f"{e['file']}:{e['tool']}: `{path}` does not resolve to a leaf command")
    assert not failures, "Stale command paths in aitbc_mcp_cli_tools.py:\n" + "\n".join(failures)


def test_hand_written_tools_forward_only_real_flags():
    """Flags emitted by the hand file must exist on the resolved command."""
    failures: list[str] = []
    for e in _hand_emissions():
        tokens = list(e["sub_tokens"] or []) + list(e["arg_tokens"] or [])
        cmd, err = _resolve_leaf(e["group"], tokens)
        if err or cmd is None or isinstance(cmd, click.Group):
            continue  # path failures are reported by the resolver test
        path = f"aitbc {e['group']} {' '.join(tokens)}".rstrip()
        leaf_real = _real_flags(cmd)
        top = gen.cli.commands.get(e["group"])
        group_real = _real_flags(top) if isinstance(top, click.Group) else leaf_real
        for flag in sorted(e["leaf_flags"]):
            if flag not in leaf_real:
                failures.append(f"{e['file']}:{e['tool']}: emits --{flag} but `{path}` has no such option")
        for flag in sorted(e["group_flags"]):
            if flag not in group_real:
                failures.append(
                    f"{e['file']}:{e['tool']}: emits group option --{flag} but `aitbc {e['group']}` has no such option"
                )
    assert not failures, "aitbc_mcp_cli_tools*.py emits flags the CLI does not declare:\n" + "\n".join(failures)


def _argument_slots(cmd: click.Command) -> tuple[int, int]:
    """(required_slots, capacity_slots) across the leaf's click.Argument params."""
    required = 0
    capacity = 0
    for param in cmd.params:
        if not isinstance(param, click.Argument):
            continue
        nargs = param.nargs if isinstance(param.nargs, int) else 1
        slots = nargs if nargs > 0 else 1  # nargs=-1 variadic: at least one slot
        capacity += slots if nargs > 0 else 10**6
        if param.required:
            required += slots
    return required, capacity


def test_hand_written_positional_args_match_leaf_arguments():
    """Literal ``args`` lists must fit the leaf's click.Argument slots (#4157).

    The eight audited wrappers forwarded positional args to option-only
    leaves — Click rejects ``Got unexpected extra argument`` on every call.
    A literal args list is checked against the resolved leaf's declared
    arguments: enough required slots must be covered and capacity not
    exceeded.  Dynamic ``args`` expressions are skipped (unverifiable).
    """
    failures: list[str] = []
    for e in _hand_emissions():
        arg_count = e.get("arg_count")
        if not arg_count:
            continue
        tokens = list(e["sub_tokens"] or [])
        # Literal leading arg tokens can continue the subcommand path.
        if e["arg_tokens"]:
            tokens += e["arg_tokens"]
        cmd, err = _resolve_leaf(e["group"], tokens)
        if err or cmd is None or isinstance(cmd, click.Group):
            continue  # path failures are reported by the resolver test
        required, capacity = _argument_slots(cmd)
        path = f"aitbc {e['group']} {' '.join(tokens)}".rstrip()
        if arg_count < required or arg_count > capacity:
            failures.append(
                f"{e['file']}:{e['tool']}: passes {arg_count} positional arg(s) to `{path}` "
                f"which declares {required} required / {capacity} total argument slot(s)"
            )
    # Every audited wrapper now forwards options, not positionals — a future
    # wrapper that reintroduces literal args is still checked above.
    assert not failures, "Positional args do not fit the leaf's Click arguments:\n" + "\n".join(failures)


def _dual_flag_failures(func_name: str, tool: dict, params: list, eligible) -> list[str]:
    """Return failure strings for each eligible dual-flag param without a
    tool parameter (emitted name may carry a dedup/reserved suffix)."""
    out = []
    for param in params:
        if not eligible(param):
            continue
        base = (param.name or "").replace("-", "_")
        if not any(p == base or p.startswith(base + "_") for p in tool["params"]):
            out.append(f"{func_name}: dual-flag --{param.opts[0].lstrip('-')} has no parameter")
    return out


def test_dual_flag_parameters_are_tri_state():
    """A dual ``--x``/``--no-x`` parameter must be an optional bool (tri-state)."""
    tools = _emitted_tools()
    failures: list[str] = []
    for path, cmd in _leaf_commands():
        func_name = gen.path_to_func_name(path)
        tool = tools.get(func_name)
        if tool is None:
            continue
        path_skips = gen.SKIP_OPTIONS_BY_PATH.get(path, frozenset())
        chosen = gen._choose_format_options(cmd)

        def eligible(param, chosen=chosen, path_skips=path_skips) -> bool:
            if not isinstance(param, click.Option) or not getattr(param, "secondary_opts", None):
                return False
            if chosen.get(param.name or "") is not param:
                return False
            if (param.name or "").replace("-", "_") in path_skips:
                return False
            return not gen.is_excluded_option(param)

        failures.extend(_dual_flag_failures(func_name, tool, cmd.params, eligible))
    assert not failures, "\n".join(failures)


def _flag_param_map(cmd: click.Command) -> dict[str, click.Option]:
    """Every real ``--flag`` spelling (primary + secondary) -> its Option."""
    out: dict[str, click.Option] = {}
    for p in cmd.params:
        if isinstance(p, click.Option):
            for name in _real_flag_names(p):
                out[name] = p
    return out


def _is_flag_option(param: click.Option) -> bool:
    """Click options that take no value: bool flags, flag_value, count."""
    return bool(
        getattr(param, "is_flag", False)
        or getattr(param, "is_bool_flag", False)
        or getattr(param, "flag_value", None) is not None
        or getattr(param, "count", False)
    )


def _flag_kind_failures(e: dict[str, Any], gen) -> list[str]:
    """Kind mismatches for one wrapper emission (empty when clean)."""
    tokens = list(e["sub_tokens"] or []) + list(e["arg_tokens"] or [])
    cmd, err = _resolve_leaf(e["group"], tokens)
    if err or cmd is None or isinstance(cmd, click.Group):
        return []  # path failures are reported by the resolver test
    path = f"aitbc {e['group']} {' '.join(tokens)}".rstrip()
    leaf_map = _flag_param_map(cmd)
    top = gen.cli.commands.get(e["group"])
    group_map = _flag_param_map(top) if isinstance(top, click.Group) else leaf_map
    failures: list[str] = []
    for _scope, kinds, fmap in (
        ("leaf", e["leaf_kinds"], leaf_map),
        ("group", e["group_kinds"], group_map),
    ):
        failures.extend(_scope_kind_failures(f"{e['file']}:{e['tool']}", path, kinds, fmap))
    return failures


def _scope_kind_failures(
    label: str,
    path: str,
    kinds: dict[str, str],
    fmap: dict[str, click.Option],
) -> list[str]:
    failures: list[str] = []
    for flag, kind in kinds.items():
        if kind == "dynamic":
            continue
        param = fmap.get(flag)
        if param is None:
            continue  # unknown flag — reported by the real-flags test
        if kind == "valued" and _is_flag_option(param):
            failures.append(
                f"{label}: emits --{flag}=<value> but `{path}` declares it a flag (Click rejects 'does not take a value')"
            )
        elif kind == "bare" and not _is_flag_option(param):
            failures.append(
                f"{label}: emits bare --{flag} but `{path}` declares it a value option (Click rejects 'requires an argument')"
            )
    return failures


def test_hand_written_flag_value_kinds_match_click():
    """Statically-known option values must match the Click option's arity (#4158).

    A Click flag given ``=value`` is rejected ("Option '--x' does not take a
    value") and a value option emitted bare is rejected ("requires an
    argument") — option-*name* parity cannot see either.  Only constant
    dict values are checked; dynamic expressions are skipped.
    """
    failures: list[str] = []
    for e in _hand_emissions():
        failures.extend(_flag_kind_failures(e, gen))
    assert not failures, "Option value kinds mismatch the Click declarations:\n" + "\n".join(failures)
