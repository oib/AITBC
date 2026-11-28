"""#3241 — alembic chain-integrity pins for every migration-bearing service.

#3216 shipped a migration reusing revision ``h8i9j0k1l2m3`` — alembic ended
up with two heads carrying the SAME revision id and a deploy would have
wedged pool-hub exactly like the incident #3213 fixed. Nothing in the pin
surface exercised the migration chain; the validator caught it by hand.

For each service with an alembic chain this suite asserts:

- every ``versions/*.py`` declares a literal ``revision``/``down_revision``
  (module level, the alembic convention — all 113 files comply today);
- revision ids are unique across ``versions/`` — the #3216 collision genus;
- every ``down_revision`` resolves to a declared revision — a broken link
  is a chain that can never reach head;
- exactly one head — ``alembic heads`` equivalent computed statically;
- ``alembic upgrade head`` succeeds on a scratch SQLite database, run the
  same way each service's own env.py resolves its target (per-service env
  vars below — ``URL`` for edge, ``CHAIN_ID`` for blockchain-node's
  chain-inference migration, ``+aiosqlite`` only where the env needs the
  async driver).

Mutation check: duplicating a revision id in any ``versions/`` dir kills
the uniqueness pin; adding a second head kills the single-head pin.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# service -> (versions dir, src dir on PYTHONPATH, extra env for the scratch upgrade)
SERVICES: dict[str, tuple[str, str, dict[str, str]]] = {
    "blockchain-node": (
        "apps/blockchain-node/migrations/versions",
        "apps/blockchain-node/src",
        # The escrow chain-scope migration falls back to CHAIN_ID when the
        # scratch DB has no blocks/accounts to infer from.
        {"CHAIN_ID": "bc-2"},
    ),
    "coordinator-api": ("apps/coordinator-api/alembic/versions", "apps/coordinator-api/src", {}),
    "edge": ("apps/edge/alembic/versions", "apps/edge/src", {}),
    "governance": ("apps/governance/alembic/versions", "apps/governance/src", {}),
    "gpu": ("apps/gpu/alembic/versions", "apps/gpu/src", {}),
    "pool-hub": ("apps/pool-hub/migrations/versions", "apps/pool-hub/src", {}),
    "trading": ("apps/trading/alembic/versions", "apps/trading/src", {}),
}

# Services whose env.py consumes the async-driver URL form (pool-hub builds
# an async engine; edge/gpu/governance/trading strip "+aiosqlite" back to the
# sync driver Alembic needs). blockchain-node and coordinator-api take the
# plain sync form.
_ASYNC_URL_SERVICES = {"edge", "gpu", "governance", "pool-hub", "trading"}


def _versions_dir(service: str) -> Path:
    return REPO_ROOT / SERVICES[service][0]


def _service_dir(service: str) -> Path:
    # apps/<svc> is the parent of both known versions layouts.
    return _versions_dir(service).parents[1]


def _module_assigns(tree: ast.Module) -> dict[str, object]:
    """Module-level ``name = <literal>`` assignments (revision/down_revision)."""
    out: dict[str, object] = {}
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        if target in ("revision", "down_revision") and value is not None:
            try:
                out[target] = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                out[target] = "<non-literal>"
    return out


def _revision_graph(service: str) -> tuple[dict[str, str], set[str], list[str]]:
    """({revision_id: filename}, {down_revision ids}, [unparsed files])."""
    revisions: dict[str, str] = {}
    downs: set[str] = set()
    unparsed: list[str] = []
    for path in sorted(_versions_dir(service).glob("*.py")):
        if path.name == "__init__.py":
            continue
        assigns = _module_assigns(ast.parse(path.read_text(encoding="utf-8")))
        rev, down = assigns.get("revision"), assigns.get("down_revision")
        if not isinstance(rev, str) or rev == "<non-literal>":
            unparsed.append(path.name)
            continue
        if rev in revisions:
            unparsed.append(f"{path.name} (duplicate revision {rev!r} also in {revisions[rev]})")
            continue
        revisions[rev] = path.name
        if isinstance(down, str):
            downs.add(down)
        elif isinstance(down, (tuple, list)):
            downs.update(d for d in down if isinstance(d, str))
    return revisions, downs, unparsed


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_revision_ids_unique_and_parseable(service: str) -> None:
    """Every version file declares a literal revision id, unique across versions/."""
    revisions, _downs, unparsed = _revision_graph(service)
    assert not unparsed, f"{service}: unparsed or duplicate revision ids: {unparsed}"
    assert revisions, f"{service}: no revision files found"


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_single_alembic_head(service: str) -> None:
    """Exactly one head — the #3216 duplicate-id collision produced two."""
    revisions, downs, unparsed = _revision_graph(service)
    assert not unparsed
    heads = sorted(rev for rev in revisions if rev not in downs)
    assert len(heads) == 1, f"{service}: expected exactly one alembic head, found {heads}"


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_down_revisions_resolve(service: str) -> None:
    """Every down_revision points at a declared revision — no broken links."""
    revisions, downs, unparsed = _revision_graph(service)
    assert not unparsed
    dangling = sorted(downs - set(revisions))
    assert not dangling, f"{service}: down_revision(s) with no matching revision: {dangling}"


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_alembic_upgrade_head_on_scratch_sqlite(service: str, tmp_path: Path) -> None:
    """`alembic upgrade head` must run clean on an empty scratch database."""
    _versions_dir(service)  # sanity: the chain exists
    service_dir = _service_dir(service)
    src_dir = REPO_ROOT / SERVICES[service][1]
    db_file = tmp_path / f"{service}.db"
    driver = "+aiosqlite" if service in _ASYNC_URL_SERVICES else ""
    env = os.environ.copy()
    for var in ("DB_TYPE", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASS"):
        env.pop(var, None)
    if service == "edge":
        # edge env.py resolves through its settings object and reads the
        # bare URL var, not DATABASE_URL.
        env["URL"] = f"sqlite{driver}:///{db_file}"
    else:
        env["DATABASE_URL"] = f"sqlite{driver}:///{db_file}"
    env.update(SERVICES[service][2])
    env["PYTHONPATH"] = f"{src_dir}:{REPO_ROOT}"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=service_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, (
        f"alembic upgrade head failed for {service} (exit {result.returncode}):\n"
        f"STDOUT tail:\n{result.stdout[-3000:]}\nSTDERR tail:\n{result.stderr[-3000:]}"
    )
