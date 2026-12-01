"""add provider_kind to miner and marketplaceoffer (#3133 MKT-PROVTYPE-1)

The marketplace restructure needs the compute-vs-software provider
distinction queryable in the data model. ``miner.provider_kind`` carries
``compute_gpu | software_service | hybrid`` on the provider identity row;
``marketplaceoffer.provider_kind`` mirrors it on offer rows so the unified
offer view can filter without a join.

Existing rows backfill from capability markers via the same
``derive_provider_kind`` the registration path uses (GPU capability keys →
compute, service keys → software, both → hybrid, neither → the fleet's
historical ``compute_gpu`` default). Offers inherit their provider miner's
kind; offers with no matching miner row keep the column default.

Columns are additive with a server default, so fresh databases (built by
``create_all``) and upgraded ones converge. The inspector guard follows the
``i3j4k5l6m7n8`` pattern; the data backfill only runs against a live bind —
offline SQL generation emits the DDL only.

Revision ID: j4k5l6m7n8o9
Revises: d2995pdup001
Create Date: 2026-12-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy import inspect


# revision identifiers, used by Alembic.
revision: str = "j4k5l6m7n8o9"
down_revision: str | Sequence[str] | None = "d2995pdup001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_DEFAULT = "compute_gpu"


def _table_state(table: str) -> tuple[set[str], set[str]]:
    """Return (column names, index names) for ``table``.

    Offline SQL mode has no bind — report the pre-migration historical
    state so upgrade() emits the DDL unconditionally.
    """
    if context.is_offline_mode():
        return set(), set()
    bind = op.get_bind()
    inspector = inspect(bind)
    if table not in inspector.get_table_names():
        return set(), set()
    columns = {c["name"] for c in inspector.get_columns(table)}
    indexes = {i["name"] for i in inspector.get_indexes(table)}
    return columns, indexes


def _add_kind_column(table: str, index_name: str) -> None:
    columns, indexes = _table_state(table)
    if "provider_kind" not in columns:
        op.add_column(
            table,
            sa.Column("provider_kind", sa.String(), nullable=False, server_default=_KIND_DEFAULT),
        )
    if index_name not in indexes:
        op.create_index(index_name, table, ["provider_kind"], unique=False)


def _drop_kind_column(table: str, index_name: str) -> None:
    columns, indexes = _table_state(table)
    if index_name in indexes or context.is_offline_mode():
        op.drop_index(index_name, table_name=table)
    if "provider_kind" in columns or context.is_offline_mode():
        op.drop_column(table, "provider_kind")


def _backfill_miners() -> None:
    """Re-derive each miner's kind from its capabilities JSON."""
    import json

    from coordinator_api.contexts.infrastructure.domain.miner import derive_provider_kind

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, capabilities FROM miner")).fetchall()
    for miner_id, capabilities in rows:
        # Raw sa.text bypasses the JSON column type — SQLite hands back the
        # stored TEXT, Postgres JSONB a dict. Normalise both.
        if isinstance(capabilities, str):
            try:
                capabilities = json.loads(capabilities)
            except ValueError:
                capabilities = {}
        caps = capabilities if isinstance(capabilities, dict) else {}
        kind = derive_provider_kind(caps)
        bind.execute(
            sa.text("UPDATE miner SET provider_kind = :kind WHERE id = :id"),
            {"kind": kind, "id": miner_id},
        )


def _backfill_offers() -> None:
    """Offers inherit their provider miner's kind; unmatched keep the default."""
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE marketplaceoffer SET provider_kind = ("
            "  SELECT m.provider_kind FROM miner m WHERE m.id = marketplaceoffer.provider"
            ") WHERE provider IN (SELECT id FROM miner)"
        )
    )


def upgrade() -> None:
    _add_kind_column("miner", "ix_miner_provider_kind")
    _add_kind_column("marketplaceoffer", "ix_marketplaceoffer_provider_kind")
    if not context.is_offline_mode():
        _backfill_miners()
        _backfill_offers()


def downgrade() -> None:
    _drop_kind_column("marketplaceoffer", "ix_marketplaceoffer_provider_kind")
    _drop_kind_column("miner", "ix_miner_provider_kind")
