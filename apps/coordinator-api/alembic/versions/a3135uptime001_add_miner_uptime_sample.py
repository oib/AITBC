"""add miner_uptime_sample table

Revision ID: a3135uptime001
Revises: j4k5l6m7n8o9
Create Date: 2026-11-26 12:00:00.000000+00:00

#3135 (REP-UPTIME-1): the reputation derivation's ``uptime`` subscore was a
point-in-time approximation (``Miner.status`` + ``last_heartbeat``
freshness). ``MinerUptimeSampler`` now records one availability sample per
miner per sample bucket so the derivation can score the measured online
fraction over the trailing 24 h window once a miner has enough samples.

``sampled_at`` is floored to ``COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS``
(default 60 s), and the ``(miner_id, sampled_at)`` unique constraint makes a
re-run inside the same bucket idempotent. Samples older than
``COORDINATOR_UPTIME_SAMPLE_RETENTION_DAYS`` (default 30) are pruned by the
sampler itself, so the table stays bounded.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a3135uptime001"
down_revision: str | Sequence[str] | None = "j4k5l6m7n8o9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the miner_uptime_sample table."""
    op.create_table(
        "miner_uptime_sample",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("miner_id", sa.String(), nullable=False),
        sa.Column("sampled_at", sa.DateTime(), nullable=False),
        sa.Column("online", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["miner_id"],
            ["miner.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("miner_id", "sampled_at", name="uq_miner_uptime_sample_miner_bucket"),
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_miner_uptime_sample_miner_id"),
        "miner_uptime_sample",
        ["miner_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        op.f("ix_miner_uptime_sample_sampled_at"),
        "miner_uptime_sample",
        ["sampled_at"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    """Drop the miner_uptime_sample table."""
    op.drop_index(
        op.f("ix_miner_uptime_sample_sampled_at"),
        table_name="miner_uptime_sample",
        if_exists=True,
    )
    op.drop_index(
        op.f("ix_miner_uptime_sample_miner_id"),
        table_name="miner_uptime_sample",
        if_exists=True,
    )
    op.drop_table("miner_uptime_sample", if_exists=True)
