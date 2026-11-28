"""Add reward_payouts.last_submitted_at (#3220).

AUDIT-POOLHUB-RECONCILE-INFLIGHT-GUARD-MEASURED-FROM-FIRST-CLAIM-1: the
reconciliation in-flight guard filtered on ``created_at``, which resubmits
and reclaims never reset — a resubmitted payout was re-examined on the next
sweep instead of after ``reward_reconcile_min_age_seconds``.

``last_submitted_at`` is stamped immediately before every chain submit
(first attempt and each resubmit, via ``_pay_claim``); the sweep's min-age
filter now measures ``COALESCE(last_submitted_at, created_at)`` so rows
that never reached a submit keep the old behavior. Nullable, no default —
existing rows read as "never submitted" until their next submit.

Revision ID: l2m3n4o5p6q7
Revises: k1l2m3n4o5p6
"""

import sqlalchemy as sa
from alembic import op

revision = "l2m3n4o5p6q7"
down_revision = "k1l2m3n4o5p6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.add_column(sa.Column("last_submitted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("reward_payouts") as batch_op:
        batch_op.drop_column("last_submitted_at")
