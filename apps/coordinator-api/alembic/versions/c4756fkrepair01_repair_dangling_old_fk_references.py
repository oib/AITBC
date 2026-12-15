"""Repair FK references left dangling by d38eb9f3a80b on SQLite (#4756).

d38eb9f3a80b rebuilt five reputation/community tables via
``ALTER TABLE x RENAME TO x_old``. Since SQLite 3.25 that rename rewrites
``REFERENCES`` clauses in *other* tables, so e.g. ``agent_reward_profiles``
ended up with ``REFERENCES "agent_reputation_old"`` — a table dropped at
the end of the rebuild. The dangling reference is invisible until something
reflects the schema (alembic ``batch_alter_table``, SQLAlchemy inspection),
where it raises ``NoSuchTableError`` — which is what broke ``downgrade
base`` inside c7d1f4a9e230's batch pass on ``reward_milestones``.

d38eb9f3a80b's upgrade now sets ``PRAGMA legacy_alter_table`` so fresh
chains never corrupt; this revision repairs databases that already ran the
buggy upgrade. It is a no-op on PostgreSQL (that code path never renamed
tables) and on SQLite databases without dangling ``*_old`` references.

Revision ID: c4756fkrepair01
Revises: b6f2payuniq001
Create Date: 2026-12-15

"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "c4756fkrepair01"
down_revision: str | Sequence[str] | None = "b6f2payuniq001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK_TARGET_RE = re.compile(r'REFERENCES\s+"?([A-Za-z_][A-Za-z_0-9]*)"?')
_TMP_PREFIX = "_aitbc_fkrepair_"


def _corrupted_tables(bind: sa.engine.Connection) -> list[tuple[str, str, dict[str, str]]]:
    """Return (table, create_sql, {dangling_target: repaired_target}) rows.

    A target is dangling when it names a ``*_old`` table that does not exist
    while its base name does — the signature d38eb9f3a80b's rename left.
    """
    tables = {row[0] for row in bind.execute(sa.text("SELECT name FROM sqlite_master WHERE type='table'"))}
    out: list[tuple[str, str, dict[str, str]]] = []
    rows = bind.execute(sa.text("SELECT name, sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL")).fetchall()
    for name, create_sql in rows:
        fixes: dict[str, str] = {}
        for match in _FK_TARGET_RE.finditer(create_sql):
            target = match.group(1)
            if target.endswith("_old") and target not in tables and target[:-4] in tables:
                fixes[target] = target[:-4]
        if fixes:
            out.append((name, create_sql, fixes))
    return out


def _rebuild_table(bind: sa.engine.Connection, name: str, create_sql: str, fixes: dict[str, str]) -> None:
    """Recreate ``name`` with corrected REFERENCES targets, preserving rows and indexes."""
    tmp = f"{_TMP_PREFIX}{name}"
    index_rows = bind.execute(
        sa.text("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=:t AND sql IS NOT NULL"),
        {"t": name},
    ).fetchall()

    new_sql = create_sql
    for bad, good in fixes.items():
        new_sql = re.sub(rf'(REFERENCES\s+)"?{re.escape(bad)}"?(?![A-Za-z_0-9"])', rf'\1"{good}"', new_sql)

    # legacy_alter_table stops the rename from rewriting REFERENCES clauses in
    # other tables — the same guard d38eb9f3a80b now uses for its own renames.
    bind.execute(sa.text("PRAGMA legacy_alter_table=ON"))
    try:
        bind.execute(sa.text(f'ALTER TABLE "{name}" RENAME TO "{tmp}"'))
    finally:
        bind.execute(sa.text("PRAGMA legacy_alter_table=OFF"))

    for index_name, _ in index_rows:
        bind.execute(sa.text(f'DROP INDEX IF EXISTS "{index_name}"'))
    bind.execute(sa.text(new_sql))
    # name/tmp are sqlite_master identifiers, never caller input.
    bind.execute(sa.text(f'INSERT INTO "{name}" SELECT * FROM "{tmp}"'))  # nosec
    for _, index_sql in index_rows:
        bind.execute(sa.text(index_sql))
    bind.execute(sa.text(f'DROP TABLE "{tmp}"'))


def upgrade() -> None:
    if context.is_offline_mode() or op.get_bind().dialect.name != "sqlite":
        return
    bind = op.get_bind()
    for name, create_sql, fixes in _corrupted_tables(bind):
        _rebuild_table(bind, name, create_sql, fixes)
    remaining = _corrupted_tables(bind)
    if remaining:
        raise RuntimeError(f"FK repair incomplete; still dangling: {[(n, f) for n, _, f in remaining]}")


def downgrade() -> None:
    # The repair only rewrites REFERENCES targets back to the tables the
    # models declare; there is no prior state worth restoring — the dangling
    # *_old targets never resolved to anything.
    pass
