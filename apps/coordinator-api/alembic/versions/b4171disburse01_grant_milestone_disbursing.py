"""grant milestone DISBURSING state + payout reservation column (#4171)

Revision ID: b4171disburse01
Revises: a3135uptime001
Create Date: 2026-12-06 00:00:00.000000+00:00

Wires ``POST /v1/grants/{id}/disburse`` to a real treasury TRANSFER. The
milestone moves APPROVED -> DISBURSING as the durable reservation *before*
the chain submit (two concurrent disburses cannot both pay), and only flips
to PAID after the transfer seals. ``grant_proposal.payout_reserved_amount``
reserves approved-balance headroom across in-flight disburses so concurrent
milestones cannot overspend ``approved_amount - disbursed_amount``.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b4171disburse01"
down_revision: str | Sequence[str] | None = "a3135uptime001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    # sa.Enum labels are the member names (PENDING/PAID/...), so the new
    # label is the member name DISBURSING, not the lowercase value.
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE milestonestatus ADD VALUE IF NOT EXISTS 'DISBURSING'")
    # sqlite renders sa.Enum as VARCHAR — the new value needs no DDL.
    # add_column(if_not_exists=True) renders ADD COLUMN IF NOT EXISTS, which
    # sqlite rejects; an inspector check keeps the same idempotency on both
    # dialects (a hand-patched DB that already carries the column must not
    # fail the upgrade).
    try:
        existing = {c["name"] for c in sa.inspect(bind).get_columns("grant_proposal")}
    except sa.exc.NoInspectionAvailable:
        # Offline (--sql) mode has no inspectable connection; emit the DDL
        # unconditionally — the online path keeps the idempotency guard.
        existing = set()
    if "payout_reserved_amount" not in existing:
        op.add_column(
            "grant_proposal",
            sa.Column(
                "payout_reserved_amount",
                sa.Numeric(precision=28, scale=18),
                nullable=False,
                server_default="0",
            ),
        )


def downgrade() -> None:
    op.drop_column("grant_proposal", "payout_reserved_amount")
    # PG cannot drop an enum value without recreating the type; DISBURSING
    # rows must be reconciled to PAID/APPROVED before a downgrade anyway.
