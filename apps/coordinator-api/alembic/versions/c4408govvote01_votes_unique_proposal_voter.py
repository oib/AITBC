"""One vote per voter per proposal, enforced at the DB level (#4408)

``GovernanceService.cast_governance_vote`` guards duplicates with a
check-then-insert scan and bumps the proposal tally with an ORM
read-modify-write, but ``votes`` had no unique constraint on
``(proposal_id, voter_id)`` — two concurrent votes from the same voter
both landed, stacked weight, and lost tally increments (the
AUDIT-VAR-COORD-GOV-VOTE-DEDUPE-AND-TALLY-RACE-1 finding; same fix as
apps/governance #1610/#3064).

The index keys on ``lower(voter_id)`` because the service's duplicate
check is case-insensitive — a plain ``UNIQUE(proposal_id, voter_id)``
would let ``"Voter"``/``"voter"`` racers through. Functional indexes are
supported by both SQLite (>=3.9) and PostgreSQL.

Before creating the index, pre-existing duplicates (if any) are collapsed
to the earliest row per ``(proposal_id, lower(voter_id))`` — the same rows
the constraint now forbids. Proposal vote counters are not recomputed;
they were already inflated by those duplicates.

Revision ID: c4408govvote01
Revises: b4171disburse01
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "c4408govvote01"
down_revision: str | Sequence[str] | None = "b4171disburse01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "uq_votes_proposal_voter_ci"


def _has_index(name: str) -> bool:
    if context.is_offline_mode():
        # Offline (--sql) mode has no inspectable connection; emit the DDL
        # unconditionally — the online path keeps the idempotency guard.
        return False
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # The sqlite inspector silently skips expression-based indexes
        # (SAWarning "Skipped unsupported reflection of expression-based
        # index"), so get_indexes() never sees this functional index and
        # _has_index() lied False forever: downgrade skipped the drop and
        # the next upgrade died on "index already exists". sqlite_master
        # sees every index regardless of expression columns.
        row = bind.execute(
            sa.text("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :index_name"),
            {"index_name": name},
        ).first()
        return row is not None
    try:
        return name in {i["name"] for i in sa.inspect(bind).get_indexes("votes")}
    except sa.exc.NoSuchTableError:
        return False


def upgrade() -> None:
    if not _has_index(_INDEX_NAME):
        # Collapse rows the new constraint would reject, keeping the earliest
        # vote per (proposal_id, case-insensitive voter_id).
        op.execute(
            sa.text(
                """
                DELETE FROM votes
                WHERE vote_id NOT IN (
                    SELECT vote_id FROM (
                        SELECT vote_id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY proposal_id, lower(voter_id)
                                   ORDER BY created_at ASC, vote_id ASC
                               ) AS rn
                        FROM votes
                    ) AS ranked
                    WHERE rn = 1
                )
                """
            )
        )
        op.create_index(
            _INDEX_NAME,
            "votes",
            ["proposal_id", sa.func.lower(sa.column("voter_id"))],
            unique=True,
        )


def downgrade() -> None:
    if _has_index(_INDEX_NAME):
        op.drop_index(_INDEX_NAME, table_name="votes")
