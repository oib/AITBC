"""#3230 pin: blockchain-node Alembic refuses create_all-managed chain DBs.

Live ``chain.db`` files carry no ``alembic_version`` — their schema is owned
by ``chain_metadata.create_all`` + ``_migrate_existing_columns`` in
``aitbc_chain.database`` (verified on node2: both live databases lack the
table). This chain's baseline ``e31f486f1484`` issues unguarded
``CREATE TABLE``s, so ``alembic upgrade head`` against such a database —
reachable via the documented ``DATABASE_URL`` override in ``migrations/env.py``
— fails at the baseline and wedges the file. ``env.py`` now refuses up front
when the target has chain tables but no ``alembic_version``.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = APP_ROOT.parent.parent
REFUSAL = "refusing to migrate"


def _pythonpath() -> str:
    parts = [str(APP_ROOT / "src"), str(REPO_ROOT)]
    parts += [str(d) for d in sorted((REPO_ROOT / "packages" / "py").glob("*/src"))]
    return ":".join(parts)


def _run_alembic(db_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_path}"
    env["PYTHONPATH"] = _pythonpath()
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=APP_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _create_all_db(db_path: Path) -> None:
    """Build the schema the way a live node does — create_all, no alembic."""
    from sqlalchemy import create_engine
    # (imports every model)

    from aitbc_chain import database  # noqa: F401
    from aitbc_chain.metadata import chain_metadata

    engine = create_engine(f"sqlite:///{db_path}")
    chain_metadata.create_all(engine)
    engine.dispose()


def test_alembic_refuses_create_all_managed_db(tmp_path: Path) -> None:
    db_path = tmp_path / "chain.db"
    _create_all_db(db_path)
    result = _run_alembic(db_path)
    assert result.returncode != 0
    assert REFUSAL in result.stderr, (
        f"expected the create_all-managed refusal, got:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def test_alembic_does_not_refuse_alembic_managed_db(tmp_path: Path) -> None:
    """A database already under Alembic (alembic_version present) passes the guard."""
    db_path = tmp_path / "chain.db"
    con = sqlite3.connect(db_path)
    try:
        # 'block' exists AND alembic_version exists → mid-migration DB, not
        # create_all-managed. The guard must stay silent; whatever the
        # migrations then do is not this pin's concern.
        con.execute("CREATE TABLE block (id INTEGER PRIMARY KEY)")
        con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        con.commit()
    finally:
        con.close()
    result = _run_alembic(db_path)
    assert REFUSAL not in result.stderr
