"""PG-TARGET-1 stream 2: edge alembic graph builds an empty database.

The only shipped revision was alteration-only, so ``alembic upgrade
head`` on a fresh database produced just ``alembic_version`` and left
``init_db``/``create_all`` to build the real schema untracked. Baseline
revision ``0001b2c3d4e5`` now ``create_all``s every table registered on
``SQLModel.metadata``.

Runs on a temporary SQLite file — no live database, no PostgreSQL
service. The Edge settings require matching DATABASE_ADAPTER and
DATABASE_URL environment variables to override the migration target.
PostgreSQL coverage is a compile check under the postgresql dialect.
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

EDGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EDGE_ROOT.parent.parent


def _env(tmp_path: Path, db_name: str) -> dict[str, str]:
    env = os.environ.copy()
    url = f"sqlite:///{tmp_path / db_name}"
    env["DATABASE_URL"] = url
    env["DATABASE_ADAPTER"] = "sqlite"
    env["PYTHONPATH"] = f"{EDGE_ROOT / 'src'}:{REPO_ROOT}"
    # pydantic-settings reads the bare name; a leaked DEBUG=release is not a bool.
    env.pop("DEBUG", None)
    return env


def _run_alembic_result(tmp_path: Path, *args: str, db_name: str = "edge_migrations.db") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=EDGE_ROOT,
        env=_env(tmp_path, db_name),
        capture_output=True,
        text=True,
    )


def _run_alembic(tmp_path: Path, *args: str, db_name: str = "edge_migrations.db") -> subprocess.CompletedProcess[str]:
    result = _run_alembic_result(tmp_path, *args, db_name=db_name)
    if result.returncode != 0:
        pytest.fail(
            f"alembic {' '.join(args)} failed (exit {result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result


def _model_tables() -> set[str]:
    sys.path.insert(0, str(EDGE_ROOT / "src"))
    try:
        from aitbc_edge.schemas import database, gpu, island, metrics, serve  # noqa: F401
        from sqlmodel import SQLModel

        return set(SQLModel.metadata.tables)
    finally:
        sys.path.remove(str(EDGE_ROOT / "src"))


def test_upgrade_head_on_empty_db_creates_every_model_table(tmp_path: Path) -> None:
    db_path = tmp_path / "edge_migrations.db"
    _run_alembic(tmp_path, "upgrade", "head")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    missing = _model_tables() - tables
    assert not missing, f"model tables missing after upgrade head: {sorted(missing)}"


def test_downgrade_base_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "edge_migrations.db"
    _run_alembic(tmp_path, "upgrade", "head")
    assert _lookup_index_uniqueness(db_path) == {"edge_databases": 1, "edge_metrics": 1}
    _run_alembic(tmp_path, "downgrade", "c9f2a4b6d8e1")
    assert _lookup_index_uniqueness(db_path) == {"edge_databases": 0, "edge_metrics": 0}
    _run_alembic(tmp_path, "upgrade", "head")
    assert _lookup_index_uniqueness(db_path) == {"edge_databases": 1, "edge_metrics": 1}
    _run_alembic(tmp_path, "downgrade", "base")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    assert tables <= {"alembic_version"}, f"tables survived downgrade base: {sorted(tables)}"
    _run_alembic(tmp_path, "upgrade", "head")


def _lookup_index_uniqueness(db_path: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            table: next(row[2] for row in con.execute(f"PRAGMA index_list({table})") if row[1] == f"ix_{table}_{column}")
            for table, column in (("edge_databases", "database_id"), ("edge_metrics", "metric_id"))
        }
    finally:
        con.close()


def test_lookup_id_indexes_become_unique_from_old_nonunique_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "edge_migrations.db"
    _run_alembic(tmp_path, "upgrade", "c9f2a4b6d8e1")
    con = sqlite3.connect(db_path)
    try:
        for table, column in (("edge_databases", "database_id"), ("edge_metrics", "metric_id")):
            index_name = f"ix_{table}_{column}"
            con.execute(f"DROP INDEX {index_name}")
            con.execute(f"CREATE INDEX {index_name} ON {table} ({column})")
        con.commit()
    finally:
        con.close()

    _run_alembic(tmp_path, "upgrade", "head")
    assert _lookup_index_uniqueness(db_path) == {"edge_databases": 1, "edge_metrics": 1}


def test_lookup_id_unique_upgrade_refuses_duplicate_rows(tmp_path: Path) -> None:
    db_name = "edge_legacy_duplicates.db"
    db_path = tmp_path / db_name
    con = sqlite3.connect(db_path)
    try:
        for table, column in (("edge_databases", "database_id"), ("edge_metrics", "metric_id")):
            con.execute(f"CREATE TABLE {table} (id VARCHAR PRIMARY KEY, {column} VARCHAR)")
            con.execute(f"CREATE INDEX ix_{table}_{column} ON {table} ({column})")
            con.execute(f"INSERT INTO {table} (id, {column}) VALUES ('first', 'duplicate')")
            con.execute(f"INSERT INTO {table} (id, {column}) VALUES ('second', 'duplicate')")
        con.commit()
    finally:
        con.close()

    _run_alembic(tmp_path, "stamp", "c9f2a4b6d8e1", db_name=db_name)
    result = _run_alembic_result(tmp_path, "upgrade", "head", db_name=db_name)
    assert result.returncode != 0
    assert "edge_databases.database_id" in result.stderr + result.stdout

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for table in ("edge_databases", "edge_metrics"):
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    finally:
        con.close()


def test_baseline_tables_render_postgresql_ddl() -> None:
    sys.path.insert(0, str(EDGE_ROOT / "src"))
    try:
        from aitbc_edge.schemas import database, gpu, island, metrics, serve  # noqa: F401
        from sqlmodel import SQLModel

        for name, table in SQLModel.metadata.tables.items():
            ddl = str(sa.schema.CreateTable(table).compile(dialect=postgresql.dialect()))
            assert f"CREATE TABLE {name}" in ddl
    finally:
        sys.path.remove(str(EDGE_ROOT / "src"))


def test_documented_scratch_migration_overrides() -> None:
    readme = (EDGE_ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^```bash\n(.*?)^```", readme, re.MULTILINE | re.DOTALL)
    examples = [block for block in blocks if "/path/to/copy.db" in block]
    assert len(examples) == 1
    tokens = shlex.split(examples[0].replace("\\\n", ""))
    interpreter = tokens.index("../../venv/bin/python")
    assert tokens[interpreter + 1 :] == ["-m", "alembic", "upgrade", "head"]
    overrides = dict(token.split("=", 1) for token in tokens[:interpreter])
    assert "URL" not in overrides and "ADAPTER" not in overrides
    assert overrides["DATABASE_URL"] == "sqlite:////path/to/copy.db"
    assert overrides.get("DATABASE_ADAPTER") == "sqlite"
