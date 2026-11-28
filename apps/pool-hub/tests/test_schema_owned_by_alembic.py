"""#3213 pin: Alembic owns the whole pool-hub schema; startup must not create_all.

The app lifespan used to run ``Base.metadata.create_all``, which built every
model table — including alembic-owned ones — before ``alembic upgrade head``
ran. A restart ahead of the migration run created ``reward_shares`` outside
migration tracking on hub and hub1, so the ``g7h8i9j0k1l2`` revision failed on
``CREATE TABLE reward_shares`` and both databases wedged at ``a7f2c9d1e4b6``
with ``reward_payouts`` missing its #3058 columns.

Two guards against a regression:

- after ``alembic upgrade head`` on a scratch SQLite database, every table in
  ``Base.metadata`` exists — no table may rely on startup ``create_all``
  (``service_configs`` was the last one, now created by ``h8i9j0k1l2m3``);
- the lifespan source contains no ``create_all`` call.
"""

from __future__ import annotations

import inspect
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

POOL_HUB = Path(__file__).resolve().parents[1]
REPO_ROOT = POOL_HUB.parent.parent


def _run_alembic(tmp_path: Path, *args: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path / 'schema_owner.db'}"
    env.pop("SQLITE_URL", None)
    env.pop("POOLHUB_POSTGRES_DSN", None)
    env["PYTHONPATH"] = f"{POOL_HUB / 'src'}:{REPO_ROOT}"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=POOL_HUB,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            f"alembic {' '.join(args)} failed (exit {result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )


def test_alembic_head_creates_every_model_table(tmp_path: Path) -> None:
    """Every Base.metadata table must come from a migration, not create_all."""
    from poolhub.models import Base

    _run_alembic(tmp_path, "upgrade", "head")
    db_path = tmp_path / "schema_owner.db"
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    model_tables = set(Base.metadata.tables)
    missing = model_tables - tables
    assert not missing, (
        f"model tables with no alembic revision (startup create_all would be "
        f"their only creator — the #3213 defect): {sorted(missing)}"
    )


def test_lifespan_does_not_call_create_all() -> None:
    """Startup schema creation is what pre-empted alembic on hub/hub1.

    The original defect passed ``Base.metadata.create_all`` to ``run_sync``
    as a bound-method *reference*, so a ``create_all\\s*\\(`` regex could
    never match it — the pin was vacuous. Scan the function's AST instead:
    any ``create_all`` symbol use (attribute, name, or string constant for
    the ``getattr`` form) fails, while the explanatory comment that names
    the banned call does not.
    """
    import ast

    from poolhub.app import main

    tree = ast.parse(inspect.getsource(main.lifespan))
    uses = [
        node.lineno
        for node in ast.walk(tree)
        if (
            (isinstance(node, ast.Attribute) and node.attr == "create_all")
            or (isinstance(node, ast.Name) and node.id == "create_all")
            or (isinstance(node, ast.Constant) and node.value == "create_all")
        )
    ]
    assert not uses, (
        "pool-hub lifespan must not use Base.metadata.create_all — schema is "
        f"Alembic's job (#3213); symbol referenced at line(s) {uses}"
    )
