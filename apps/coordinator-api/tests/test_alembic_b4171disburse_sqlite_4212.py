"""#4212 pins — b4171disburse01 must run on sqlite.

``op.add_column(..., if_not_exists=True)`` renders ``ADD COLUMN IF NOT
EXISTS``, which sqlite rejects — coordinator-api's ``ExecStartPre alembic
upgrade head`` crash-looped every sqlite deployment after #4171 merged.
The migration now inspector-checks the column instead. Pins:

* upgrade adds ``payout_reserved_amount`` on a sqlite ``grant_proposal``;
* upgrade is a no-op when the column already exists (the hand-patched
  live DBs that carry the column without the revision stamp);
* no migration in the graph passes ``if_not_exists`` to ``add_column`` —
  the sqlite-incompatible spelling, class-wide.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

pytest.importorskip("alembic", reason="alembic not installed")

APP = Path(__file__).resolve().parents[1]
MIGRATION = APP / "alembic" / "versions" / "b4171disburse01_grant_milestone_disbursing.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("b4171disburse01", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _grant_proposal_table(engine: sa.engine.Engine, *, with_column: bool) -> None:
    ddl = "CREATE TABLE grant_proposal (id INTEGER PRIMARY KEY, developer_id VARCHAR"
    if with_column:
        ddl += ", payout_reserved_amount NUMERIC(28,18) DEFAULT '0' NOT NULL"
    with engine.begin() as conn:
        conn.execute(sa.text(ddl + ")"))


def _run_upgrade(engine: sa.engine.Engine) -> None:
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            _load_migration().upgrade()


def _columns(engine: sa.engine.Engine) -> set[str]:
    with engine.connect() as conn:
        return {c["name"] for c in sa.inspect(conn).get_columns("grant_proposal")}


def test_upgrade_adds_column_on_sqlite():
    engine = sa.create_engine("sqlite://")
    _grant_proposal_table(engine, with_column=False)
    _run_upgrade(engine)
    assert "payout_reserved_amount" in _columns(engine)


def test_upgrade_skips_preexisting_column():
    """The hand-patched live DBs carry the column without the revision
    stamp — the upgrade must recognise it, not crash on duplicate DDL."""
    engine = sa.create_engine("sqlite://")
    _grant_proposal_table(engine, with_column=True)
    _run_upgrade(engine)  # would raise sqlite3.OperationalError before #4212
    assert "payout_reserved_amount" in _columns(engine)


def test_no_add_column_if_not_exists_in_migration_graph():
    """Class ratchet: ``add_column(if_not_exists=True)`` is the spelling
    sqlite rejects. ``create_table``/``create_index`` uses are fine —
    sqlite supports those. Scan call sites, not bare substrings."""
    offenders = []
    for path in sorted((APP / "alembic" / "versions").glob("*.py")):
        src = path.read_text()
        idx = 0
        while True:
            idx = src.find("op.add_column(", idx)
            if idx == -1:
                break
            depth, end = 0, None
            for i in range(idx, min(idx + 2000, len(src))):
                ch = src[i]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
            call = src[idx:end] if end else src[idx:]
            if "if_not_exists" in call:
                offenders.append(f"{path.name}:{src[:idx].count(chr(10)) + 1}")
            idx += 1
    assert not offenders, f"add_column(if_not_exists=True) breaks sqlite: {offenders}"
