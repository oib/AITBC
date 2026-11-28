"""Add UniqueConstraint(api_key_hash) to miners (#3227).

``api_key_hash`` is the bearer credential: ``get_miner_from_token`` resolves
``Authorization: Bearer <key>`` by hash lookup, and ``register_miner`` only
checked the miner_id — nothing stopped two miner_ids registering the same
key, after which authentication resolved to whichever row the database
returned first.

Unlike the service_configs dedup (#1397) there is no safe survivor to pick:
every duplicate row is a distinct miner that legitimately holds the shared
credential, and rewriting a hash would break authentication for all of them.
The migration therefore refuses to run while duplicates exist — the operator
must deregister or re-key the colliding miners first — rather than silently
keeping an arbitrary one.

Revision ID: j0k1l2m3n4o5
Revises: i9j0k1l2m3n4
"""

from alembic import op
from sqlalchemy import inspect, text

revision = "j0k1l2m3n4o5"
down_revision = "i9j0k1l2m3n4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "miners" not in inspect(bind).get_table_names():
        return
    duplicates = bind.execute(
        text("SELECT api_key_hash, COUNT(*) AS n FROM miners GROUP BY api_key_hash HAVING COUNT(*) > 1")
    ).fetchall()
    if duplicates:
        hashes = ", ".join(f"{row[0][:12]}…×{row[1]}" for row in duplicates[:5])
        raise RuntimeError(
            "cannot add uq_miners_api_key_hash: duplicate api_key_hash rows exist "
            f"({len(duplicates)} hashes, e.g. {hashes}). Deregister or re-key the "
            "colliding miners, then re-run the migration."
        )
    # batch_alter_table: SQLite cannot ALTER constraints in place — the
    # copy-and-move strategy is the only portable form (same reason
    # d4c3e7f8a9b0 batches its column rebuilds).
    with op.batch_alter_table("miners") as batch_op:
        batch_op.create_unique_constraint("uq_miners_api_key_hash", ["api_key_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    if "miners" not in inspect(bind).get_table_names():
        return
    with op.batch_alter_table("miners") as batch_op:
        batch_op.drop_constraint("uq_miners_api_key_hash", type_="unique")
