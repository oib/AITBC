"""Drop incorrect reputation foreign keys.

The reputation_* and community_feedback tables store agent_id values that
are miner / workflow identifiers (e.g. 'aitbc-miner-1'), while the declared
ForeignKeys point to agent_reputation.id ('rep_*') or ai_agent_workflows.id.
Those constraints were never enforced by SQLite in production, but they make
`PRAGMA foreign_key_check` fail and mislead readers about the actual schema.

The migration reads the existing CREATE TABLE SQL from sqlite_master, removes
the FOREIGN KEY clauses, recreates the table without them, and copies the data.

Revision ID: d38eb9f3a80b
Revises: a3e7c15b8d94
Create Date: 2026-08-23 00:00:00.000000
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "d38eb9f3a80b"
down_revision: str | None = "a3e7c15b8d94"
branch_labels: str | None = None
depends_on: str | None = None

TABLES = [
    "agent_reputation",
    "reputation_events",
    "community_feedback",
    "trust_score_calculations",
    "agent_economic_profiles",
]

# Match an inline FOREIGN KEY table-constraint clause, including trailing comma
# and whitespace.  This also covers multi-column FK declarations if any exist.
_FK_RE = re.compile(
    r"\s*,?\s*FOREIGN\s*KEY\s*\([^)]+\)\s*REFERENCES\s+[^\s(]+\s*\([^)]*\)",
    re.IGNORECASE | re.DOTALL,
)


def _recreate_without_fks(table_name: str, connection: sa.Connection) -> None:
    """Recreate a table without its ForeignKey constraints, preserving data and indexes."""
    # Fetch the original CREATE TABLE statement and index definitions.
    create_row = connection.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:name"),
        {"name": table_name},
    ).fetchone()
    if create_row is None or create_row[0] is None:
        raise RuntimeError(f"Could not find CREATE TABLE SQL for {table_name}")
    create_sql = create_row[0]

    index_rows = connection.execute(
        sa.text("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=:name"),
        {"name": table_name},
    ).fetchall()
    index_sqls = [row[1] for row in index_rows if row[1] is not None]

    # Remove FOREIGN KEY(...) REFERENCES ... clauses.  Because the SQLite
    # schema stored in sqlite_master places FK constraints as separate lines,
    # a line-oriented strip is sufficient and safer than full regex parsing.
    cleaned_lines = []
    for line in create_sql.splitlines():
        stripped = line.strip()
        if _FK_RE.fullmatch(stripped):
            continue
        if re.match(r"^FOREIGN\s+KEY\s*\(", stripped, re.IGNORECASE):
            continue
        cleaned_lines.append(line)
    cleaned_sql = "\n".join(cleaned_lines)
    # If the removed FK was the last constraint, the previous item now has a
    # trailing comma before the closing ')' which is a syntax error in SQLite.
    cleaned_sql = re.sub(r",\s*\)", "\n)", cleaned_sql, count=1)

    # Rename existing table so the new table can use the original name.
    # PRAGMA legacy_alter_table=ON is load-bearing: since SQLite 3.25 a
    # RENAME rewrites FOREIGN KEY ... REFERENCES clauses in *other* tables
    # to the new name. Without it, tables like agent_reward_profiles end up
    # pointing at "<table>_old" after the old table is dropped — a dangling
    # reference that breaks any later schema reflection (#4756).
    connection.execute(sa.text("PRAGMA legacy_alter_table=ON"))
    try:
        connection.execute(sa.text(f'ALTER TABLE "{table_name}" RENAME TO "{table_name}_old"'))
    finally:
        connection.execute(sa.text("PRAGMA legacy_alter_table=OFF"))

    # Drop the old indexes.  SQLite keeps index names when the table is renamed,
    # and they will be recreated on the new table with the same names.
    for name, _ in index_rows:
        connection.execute(sa.text(f'DROP INDEX IF EXISTS "{name}"'))

    # Create the cleaned table and copy the data.
    connection.execute(sa.text(cleaned_sql))
    connection.execute(sa.text(f'INSERT INTO "{table_name}" SELECT * FROM "{table_name}_old"'))  # nosec

    # Recreate the indexes.
    for sql in index_sqls:
        connection.execute(sa.text(sql))

    # Drop the old table.
    connection.execute(sa.text(f'DROP TABLE "{table_name}_old"'))


# The incorrect constraints point at one of these two tables.
_WRONG_REFERENTS = {"agent_reputation", "ai_agent_workflows"}


def _drop_wrong_fks_sqlalchemy(bind: sa.Connection, table_name: str) -> None:
    """Dialect-agnostic path (PostgreSQL): drop the FK constraints by name.

    PostgreSQL supports ``ALTER TABLE … DROP CONSTRAINT`` directly, so there
    is no need for the table-recreation dance SQLite requires.
    """
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return
    for fk in inspector.get_foreign_keys(table_name):
        if fk.get("referred_table") in _WRONG_REFERENTS and fk.get("name"):
            op.drop_constraint(fk["name"], table_name, type_="foreignkey")


def upgrade() -> None:
    if context.is_offline_mode():
        # Offline SQL generation has no live database to introspect, and the
        # current SQLModel definitions already create these tables without the
        # incorrect foreign keys, so there is nothing to emit here.
        return
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        existing = set(sa.inspect(bind).get_table_names())
        for table in TABLES:
            # agent_economic_profiles and trust_score_calculations are dead
            # schema dropped at head by f6a7b8c9d0e1 (no-op downgrade), so they
            # are absent on a downgrade-to-base + re-upgrade walk (#4756).
            if table in existing:
                _recreate_without_fks(table, bind)
    else:
        for table in TABLES:
            _drop_wrong_fks_sqlalchemy(bind, table)


def downgrade() -> None:
    """Downgrade is a deliberate no-op.

    Re-creating the dropped FOREIGN KEY constraints would reintroduce the
    incorrect references this revision removes (agent_id values are miner /
    workflow identifiers, not agent_reputation.id / ai_agent_workflows.id
    rows), re-breaking ``PRAGMA foreign_key_check``. The upgrade only removed
    constraints — no columns or data changed — so leaving the cleaned schema
    in place is the correct downgraded state and lets ``downgrade base``
    continue past this revision (#4756).
    """
    pass
