"""Create service_configs — the last table alembic did not own (#3213).

``service_configs`` was the only ``Base.metadata`` table no revision created:
the app lifespan's ``create_all`` built it at startup while every other table
came from ``alembic upgrade head``. That split is what let startup
``create_all`` pre-empt migrations on hub/hub1 — a restart ahead of the
migration run created ``reward_shares`` outside alembic tracking and wedged
the chain at ``a7f2c9d1e4b6``. With this revision alembic owns the whole
schema, so the lifespan no longer calls ``create_all`` at all (same idiom as
coordinator-api/trading: "Schema management is Alembic's job").

The definition mirrors ``ServiceConfig`` exactly as ``create_all`` emitted it
(NOT NULL columns, client-side defaults, ``uq_service_config_miner_type``).
On databases where the table already exists — every deployment, since
``create_all`` built it — this revision is a no-op; ``f6a1b2c3d4e5`` already
added the unique constraint there.

Revision ID: h8i9j0k1l2m3
Revises: g7h8i9j0k1l2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "h8i9j0k1l2m3"
down_revision = "g7h8i9j0k1l2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "service_configs" in inspect(bind).get_table_names():
        return
    op.create_table(
        "service_configs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "miner_id",
            sa.String(64),
            sa.ForeignKey("miners.miner_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("service_type", sa.String(32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("pricing", sa.JSON(), nullable=False),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("max_concurrent", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("miner_id", "service_type", name="uq_service_config_miner_type"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "service_configs" not in inspect(bind).get_table_names():
        return
    # NOTE: on databases where the table predates this revision (built by the
    # removed lifespan create_all) a downgrade drops a table this revision did
    # not create. Downgrading below head is not a supported live operation;
    # fresh databases get the correct symmetric behaviour.
    op.drop_table("service_configs")
