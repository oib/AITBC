"""#4181 (AUDIT-MCPS-GENERATOR-FORCE-SKIP-OPERATIONS-GROUP-ENTRY-NEVER-MATCHES-1):

``FORCE_SKIP_PATHS`` contained ``("operations",)`` — a group, not a leaf —
but skips were exact-match only, so all 11 leaves of the deprecated
``aitbc operations`` alias group were still emitted as ``aitbc_operations_*``
tools (governance execute/vote/stake, agent register, …).

``_is_force_skipped`` now matches entries as path prefixes, so a group entry
skips its whole subtree; ``("operations",)`` finally does what it says.
"""

from __future__ import annotations

import importlib.util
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
def leaf_paths(gen):
    from aitbc_cli.core.main import cli

    paths = set()
    for result in gen.walk_commands(cli):
        path = tuple(result["path"])
        if path and not isinstance(result["command"], click.Group):
            paths.add(path)
    return paths


def test_every_force_skip_entry_names_or_prefixes_a_leaf(gen, leaf_paths):
    """A skip entry that matches nothing is dead config — fail loudly."""
    for entry in gen.FORCE_SKIP_PATHS:
        assert any(path[: len(entry)] == entry for path in leaf_paths), (
            f"FORCE_SKIP_PATHS entry {' '.join(entry)} matches no CLI leaf"
        )


def test_operations_group_is_fully_skipped(gen, leaf_paths):
    ops_leaves = [p for p in leaf_paths if p[0] == "operations"]
    assert len(ops_leaves) >= 10, f"expected the deprecated operations leaves, got {ops_leaves}"
    for path in ops_leaves:
        assert gen._is_force_skipped(path), f"{' '.join(path)} not skipped"


def test_no_operations_tools_emitted(gen):
    specs = gen._collect_specs("all", set())
    assert not [s for s in specs if s["path"][0] == "operations"]


def test_leaf_entries_still_match_exactly(gen):
    assert gen._is_force_skipped(("wallet", "delete"))
    assert gen._is_force_skipped(("genesis", "reset"))
    assert not gen._is_force_skipped(("wallet", "list"))
    # Prefix semantics: a group entry covers its subtree but is not itself a leaf.
    assert gen._is_force_skipped(("operations", "agent", "register"))
    assert not gen._is_force_skipped(("agent", "register"))
