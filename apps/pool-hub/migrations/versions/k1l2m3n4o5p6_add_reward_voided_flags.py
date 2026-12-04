"""Add voided flag to reward_shares and reward_payouts (#3221).

AUDIT-POOLHUB-DEREGISTERED-MINER-ID-REUSE-INHERITS-UNPAID-SHARES-AND-RETRY-PAYOUTS-1:
``DELETE /v1/miners/{id}`` kept ``reward_shares`` and ``reward_payouts``
keyed by the bare ``miner_id``, and the payout path pays to whatever wallet
the id's CURRENT registration holds — whoever re-registers a deleted id
collected its unpaid shares and 'retry' payouts.

Deregistration now sets ``voided`` on both tables in the same transaction
as the miner delete: unpaid shares stop counting toward payouts and
pending/failed/retry payout rows become terminal for the sweep and the
claim-resurrection path. Existing rows default to ``voided = false`` —
only deregistrations from this revision onward forfeit; shares/payouts
orphaned by EARLIER deregistrations remain payable and are an ops
data-reconciliation question, flagged on the issue.

Revision ID: k1l2m3n4o5p6
Revises: j0k1l2m3n4o5
"""

import sqlalchemy as sa
from alembic import op

revision = "k1l2m3n4o5p6"
down_revision = "j0k1l2m3n4o5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("reward_shares") as batch_op:
        batch_op.add_column(sa.Column("voided", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.add_column(sa.Column("voided", sa.Boolean(), server_default=sa.text("false"), nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.drop_column("voided")
    with op.batch_alter_table("reward_shares") as batch_op:
        batch_op.drop_column("voided")
