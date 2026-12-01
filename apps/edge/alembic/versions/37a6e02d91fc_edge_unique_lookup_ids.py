"""Make edge lookup identifiers unique.

edge_databases.database_id and edge_metrics.metric_id are public lookup keys,
not display labels. Non-unique indexes allowed concurrent writes or 32-bit
metric-ID collisions to create ambiguous rows. This migration converts their
existing indexes to unique indexes without rewriting or deleting data.

Revision ID: 37a6e02d91fc
Revises: c9f2a4b6d8e1
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "37a6e02d91fc"
down_revision: str | Sequence[str] | None = "c9f2a4b6d8e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOOKUP_IDS = (("edge_databases", "database_id"), ("edge_metrics", "metric_id"))


def _check_no_duplicates(bind: sa.engine.Connection, table_name: str, column_name: str) -> None:
    table = sa.table(table_name, sa.column(column_name))
    column = table.c[column_name]
    duplicated = bind.execute(
        sa.select(sa.literal(1)).select_from(table).group_by(column).having(sa.func.count() > 1).limit(1)
    ).first()
    if duplicated is not None:
        raise RuntimeError(f"Cannot make {table_name}.{column_name} unique: resolve duplicate IDs before upgrading")


def _set_uniqueness(unique: bool) -> None:
    bind = op.get_bind()
    inspector = None if context.is_offline_mode() else sa.inspect(bind)
    edits = []
    for table_name, column_name in _LOOKUP_IDS:
        index_name = f"ix_{table_name}_{column_name}"
        existing = None
        if inspector is not None:
            if not inspector.has_table(table_name):
                continue
            existing = next((idx for idx in inspector.get_indexes(table_name) if idx["name"] == index_name), None)
            if existing is not None and bool(existing.get("unique")) == unique:
                continue
        edits.append((table_name, column_name, index_name, existing is not None or inspector is None))

    if unique and inspector is not None:
        for table_name, column_name, _index_name, _had_index in edits:
            _check_no_duplicates(bind, table_name, column_name)

    for table_name, column_name, index_name, had_index in edits:
        if had_index:
            op.drop_index(index_name, table_name=table_name)
        op.create_index(index_name, table_name, [column_name], unique=unique)


def upgrade() -> None:
    _set_uniqueness(True)


def downgrade() -> None:
    _set_uniqueness(False)
