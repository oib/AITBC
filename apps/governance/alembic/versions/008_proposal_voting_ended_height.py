"""Anchor the execution timelock at the real end of voting (#5122)

``voting_ends_block`` is the *planned* end height fixed at creation; the real
chain height when wall-clock voting ends is higher whenever the fleet beats
the configured cadence, so the timelock measured from the planned block is
partly spent before it starts. ``voting_ended_height`` records the first chain
height observed at-or-after ``voting_ends`` and becomes the timelock anchor.
Nullable — pre-existing rows stamp at their first post-upgrade observation.

Revision ID: 008
Revises: 007
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "008"
down_revision: str | Sequence[str] | None = "007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has_column("proposals", "voting_ended_height"):
        op.add_column("proposals", sa.Column("voting_ended_height", sa.Integer(), nullable=True))


def downgrade() -> None:
    if _has_column("proposals", "voting_ended_height"):
        op.drop_column("proposals", "voting_ended_height")
