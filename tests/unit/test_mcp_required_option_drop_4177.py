"""#4177 (AUDIT-MCPS-GENERATED-TOOLS-REQUIRED-SECRET-OPTION-DROPPED-CANNOT-SUCCEED-1):

``aitbc_network_force_sync`` and ``aitbc_trade_settle`` could never succeed:
the generator dropped their required options ``--admin-private-key`` and
``--secret`` as secret values (MCP-SECRETS-1) but still emitted the tools —
the dry run showed a command the CLI rejects and a confirmed call ended in
Click's "Missing option".

The generator now refuses to emit any tool whose required CLI option or
positional argument it dropped (``spec["dropped_required"]``), printing a
skip note; the commands stay reachable through ``run_aitbc_cli``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import click
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATOR = REPO_ROOT / "scripts" / "dev" / "generate_mcp_cli_tools.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_mcp_cli_tools", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gen():
    return _load_generator()


@pytest.fixture(scope="module")
def all_specs(gen):
    return gen._collect_specs("all", set())


def test_audit_paths_detected_as_dropped_required(gen):
    from aitbc_cli.core.main import cli
    from aitbc_cli.utils.help_quality import walk_commands

    found = {}
    for result in walk_commands(cli):
        path = tuple(result["path"])
        if path in {("network", "force-sync"), ("trade", "settle")}:
            found[path] = gen.parse_command(result["command"], path)["dropped_required"]
    assert found[("network", "force-sync")] == ["admin-private-key"]
    assert found[("trade", "settle")] == ["secret"]


def test_unusable_tools_are_not_emitted(all_specs):
    paths = {tuple(spec["path"]) for spec in all_specs}
    assert ("network", "force-sync") not in paths
    assert ("trade", "settle") not in paths


def test_no_emitted_spec_drops_a_required_param(gen, all_specs):
    """Every emitted spec must cover each required Click param it declares."""
    emitted = {tuple(spec["path"]): spec for spec in all_specs}
    for path, spec in emitted.items():
        emitted_flags = {o["flag"] for o in spec["options"] + spec.get("group_options", [])}
        {p["py_name"] for p in spec["positional"]}
        for param in spec["command"].params:
            if not getattr(param, "required", False):
                continue
            if isinstance(param, click.Option):
                flag = gen.get_flag_name(param)
                assert flag in emitted_flags, f"{' '.join(path)}: required option {flag} missing from emitted tool"
            elif isinstance(param, click.Argument):
                arg_name = (param.name or "").replace("-", "_")
                covered = any(arg_name in p["py_name"] or p["py_name"] in arg_name for p in spec["positional"])
                # _unique_py_name may suffix collisions; exact match preferred
                assert covered or any(p["py_name"].startswith(arg_name) for p in spec["positional"]), (
                    f"{' '.join(path)}: required argument {arg_name} missing from emitted tool"
                )


def test_destructive_gate_still_covers_skipped_paths():
    """Skipping generation must not open the generic lanes: the destructive
    token sets still name force-sync/settle so run_aitbc_cli demands confirm."""
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))
    import aitbc_mcp_cli_helpers as helpers  # noqa: E402

    assert helpers._is_aitbc_subcommand_destructive(["force-sync"], group="network")
    assert helpers._is_aitbc_subcommand_destructive(["settle"], group="trade")
    assert not helpers._is_aitbc_subcommand_read_only(["force-sync"], group="network")
    assert not helpers._is_aitbc_subcommand_read_only(["settle"], group="trade")
