"""Record the execution claim time for stranded-execute recovery (#5126)

``execution_claimed_at`` is written by the same atomic UPDATE that claims an
execution (SUCCEEDED -> EXECUTING, #2874). A crash between claim and stamp
used to leave the row EXECUTING forever: the recovery sweep reads the claim
age and, past the limit, checks the chain — stamping when the EXECUTE
sealed, releasing back to SUCCEEDED when it never will. Nullable —
pre-existing rows are the stranded backlog; recovery treats NULL as
immediately eligible (the probes gate every outcome).

Revision ID: 009
Revises: 008
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "009"
down_revision: str | Sequence[str] | None = "008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has_column("proposals", "execution_claimed_at"):
        op.add_column("proposals", sa.Column("execution_claimed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    if _has_column("proposals", "execution_claimed_at"):
        op.drop_column("proposals", "execution_claimed_at")
