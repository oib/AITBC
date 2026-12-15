"""Add missing indexes on MarketplaceOffer.status, MarketplaceBid.status, and Job.state

These columns are frequently filtered in queries (e.g. `WHERE status = 'available'`,
`WHERE state = 'QUEUED'`) but had no index, causing full table scans.

Indexes are created with ``if_not_exists=True`` so the migration is safe to run
on databases that already have the indexes (e.g. fresh DBs created after the
model update).

Revision ID: add_marketplace_job_indexes
Revises: migrate_marketplace_to_numeric
Create Date: 2026-07-06 00:00:04.000000

"""

from alembic import context, op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "add_marketplace_job_indexes"
down_revision = "add_job_cross_chain_columns"
branch_labels = None
depends_on = None


# (table, column, index_name) for each index.
_INDEXES: list[tuple[str, str, str]] = [
    ("marketplaceoffer", "status", "ix_marketplaceoffer_status"),
    ("marketplace_bid", "status", "ix_marketplace_bid_status"),
    ("job", "state", "ix_job_state"),
]


def upgrade() -> None:
    # marketplace_bid is dead schema dropped at head by f6a7b8c9d0e1, whose
    # downgrade is an intentional no-op — absent on a downgrade-to-base +
    # re-upgrade walk. ``if_not_exists`` guards the index name, not the table
    # (#4756).
    _existing = None if context.is_offline_mode() else set(sa.inspect(op.get_bind()).get_table_names())
    for table, column, index_name in _INDEXES:
        if _existing is None or table in _existing:
            op.create_index(index_name, table, [column], if_not_exists=True)


def downgrade() -> None:
    for table, _column, index_name in _INDEXES:
        op.drop_index(index_name, table_name=table, if_exists=True)
