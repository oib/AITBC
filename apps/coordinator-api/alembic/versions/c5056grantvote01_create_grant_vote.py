"""grant_vote table — database-enforced one-vote-per-voter (#5056)

Revision ID: c5056grantvote01
Revises: c4756fkrepair01
Create Date: 2026-12-23 00:00:00.000000+00:00

One-vote-per-voter rode in ``grant_proposal.proposal_metadata.voters`` — a
JSON blob checked and extended in memory while the counter increment was
atomic SQL-side, so two parallel votes from one voter both passed the
check and both counted. The unique (grant_id, voter_id) constraint on this
table makes the rule the database's, enforced inside the same transaction
as the counter increment. Pre-existing metadata-recorded voters stay
enforced by a read-compat check in the service; no backfill is possible
(the metadata carries no vote direction or power) or needed.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "c5056grantvote01"
down_revision: str | Sequence[str] | None = "c4756fkrepair01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if "grant_vote" in sa.inspect(bind).get_table_names():
        # a hand-patched DB that already carries the table must not fail the upgrade
        return
    op.create_table(
        "grant_vote",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("grant_id", sa.String(), sa.ForeignKey("grant_proposal.id"), nullable=False),
        sa.Column("voter_id", sa.String(), nullable=False),
        sa.Column("vote", sa.String(), nullable=False),
        sa.Column("voting_power", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("grant_id", "voter_id", name="uq_grant_vote_grant_voter"),
    )
    op.create_index("ix_grant_vote_grant_id", "grant_vote", ["grant_id"])
    op.create_index("ix_grant_vote_voter_id", "grant_vote", ["voter_id"])


def downgrade() -> None:
    op.drop_index("ix_grant_vote_voter_id", table_name="grant_vote")
    op.drop_index("ix_grant_vote_grant_id", table_name="grant_vote")
    op.drop_table("grant_vote")
