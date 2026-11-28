"""Add reward_share_evidence idempotency table (#3216).

AUDIT-POOLHUB-VERIFIED-SHARE-RETRY-DOUBLE-COUNTS-NO-EVIDENCE-IDEMPOTENCY-1:
``record_verified_share`` accumulated shares on every call and overwrote
``reward_shares.evidence_tx_hash``, so a retried or replayed feed call
double-counted a miner's payable shares. This table records each
``evidence_tx_hash`` once, in the same transaction as the share write; the
unique constraint makes a repeated hash a no-op (identical payload) or a
rejected conflict (different payload) instead of a second share write.

Revision ID: h8i9j0k1l2m3
Revises: g7h8i9j0k1l2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "i9j0k1l2m3n4"
down_revision = "h8i9j0k1l2m3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reward_share_evidence",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("evidence_tx_hash", sa.String(128), nullable=False),
        sa.Column("miner_id", sa.String(64), nullable=False),
        sa.Column("chain_id", sa.String(64), nullable=False),
        sa.Column("epoch_number", sa.Integer(), nullable=False),
        sa.Column("shares", sa.Integer(), nullable=False),
        sa.Column("jobs_completed", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("evidence_tx_hash", name="uq_reward_share_evidence_tx_hash"),
    )


def downgrade() -> None:
    op.drop_table("reward_share_evidence")
