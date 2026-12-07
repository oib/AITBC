"""Add reward_payouts.submit_nonce (#4431).

AUDIT-SWE-POOLHUB-REWARD-RECONCILE-ORDER-DOUBLE-PAY-1: the reconcile sweep
resubmitted a proven-absent payout at a FRESH probed nonce, so a payout that
sealed mid-check (or sat outside a truncated mempool window) was paid twice.
``submit_nonce`` records the signer nonce of the last submit in the same
pre-submit commit as tx_hash/recipient/last_submitted_at; the resubmit path
reuses it so the retry occupies the SAME nonce slot — at most one tx per
(sender, nonce) can ever seal.

Nullable, no default — rows that predate the column (or never reached a
submit) read as NULL and the resubmit falls back to a fresh probe, exactly
like last_submitted_at's created_at fallback.

Revision ID: m3n4o5p6q7r8
Revises: l2m3n4o5p6q7
"""

import sqlalchemy as sa
from alembic import op

revision = "m3n4o5p6q7r8"
down_revision = "l2m3n4o5p6q7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.add_column(sa.Column("submit_nonce", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.drop_column("submit_nonce")
