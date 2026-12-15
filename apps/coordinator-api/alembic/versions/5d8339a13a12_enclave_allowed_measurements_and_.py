"""enclave_allowed_measurements_and_attestation_registered

Revision ID: 5d8339a13a12
Revises: 4e8b7c2d1f0a
Create Date: 2026-08-25 18:39:44.924717+00:00

"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


# revision identifiers, used by Alembic.
revision: str = "5d8339a13a12"
down_revision: str | Sequence[str] | None = "4e8b7c2d1f0a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add allowed_measurements to enclave_identity and registered to tee_attestation."""
    from alembic import context

    # Offline SQL generation uses a MockConnection that cannot be inspected. In
    # that mode the columns are emitted as ADD COLUMN and the DML backfill is
    # skipped; real backfill happens when the migration runs online.
    if context.is_offline_mode():
        op.add_column(
            "enclave_identity",
            sa.Column("allowed_measurements", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        )
        op.add_column(
            "tee_attestation",
            sa.Column("registered", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
        return

    bind = op.get_bind()
    existing_tee_cols = {c["name"] for c in inspect(bind).get_columns("tee_attestation")}
    existing_enclave_cols = {c["name"] for c in inspect(bind).get_columns("enclave_identity")}

    if "allowed_measurements" not in existing_enclave_cols:
        op.add_column(
            "enclave_identity",
            sa.Column("allowed_measurements", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        )
    if "registered" not in existing_tee_cols:
        op.add_column(
            "tee_attestation",
            sa.Column("registered", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
    # Backfill existing attestations: mark as registered only when an ACTIVE
    # EnclaveIdentity exists for the same enclave_id.
    op.execute(
        """
        UPDATE tee_attestation
        SET registered = true
        WHERE status != 'rejected'
          AND enclave_id IN (
              SELECT enclave_id FROM enclave_identity WHERE status = 'active'
          )
        """
    )


def downgrade() -> None:
    """Remove the new columns.

    ``b2375tee0drop`` (#2375) drops both tables and its downgrade is an
    intentional no-op, so on a downgrade-to-base walk the tables are already
    gone by the time this revision runs. Guard on table/column presence —
    same inspect-based tolerance the upgrade path already uses.
    """
    from alembic import context

    if context.is_offline_mode():
        op.drop_column("tee_attestation", "registered")
        op.drop_column("enclave_identity", "allowed_measurements")
        return

    bind = op.get_bind()
    insp = inspect(bind)
    tee_cols = {c["name"] for c in insp.get_columns("tee_attestation")} if insp.has_table("tee_attestation") else set()
    enclave_cols = {c["name"] for c in insp.get_columns("enclave_identity")} if insp.has_table("enclave_identity") else set()
    if "registered" in tee_cols:
        op.drop_column("tee_attestation", "registered")
    if "allowed_measurements" in enclave_cols:
        op.drop_column("enclave_identity", "allowed_measurements")
