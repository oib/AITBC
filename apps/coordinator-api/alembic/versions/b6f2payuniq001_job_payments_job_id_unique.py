"""One job_payments row per job_id (B6 F2)

Revision ID: b6f2payuniq001
Revises: c4408govvote01
Create Date: 2026-12-10

Nov 2025 duplicate pairs were displaced-sibling bookkeeping (F1 pruned
metadata); this migration deletes extra rows per job, keeping
``jobs.payment_id`` when set (same keeper rule as ``OrphanPaymentPruner``),
then enforces ``UNIQUE(job_id)`` so concurrent ``create_payment`` racers fail
at the DB instead of leaving siblings.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6f2payuniq001"
down_revision: str | Sequence[str] | None = "c4408govvote01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "job_payments"
_OLD_INDEX = "ix_job_payments_job_id"
_UNIQUE_INDEX = "uq_job_payments_job_id"


def _has_index(name: str) -> bool:
    try:
        return name in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    except sa.exc.NoSuchTableError:
        return False


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        dup_jobs = bind.execute(
            sa.text(
                """
                SELECT COUNT(*) FROM (
                    SELECT job_id FROM job_payments GROUP BY job_id HAVING COUNT(*) > 1
                )
                """
            )
        ).scalar_one()
        if dup_jobs:
            op.execute(
                sa.text(
                    """
                    DELETE FROM job_payments
                    WHERE id NOT IN (
                        SELECT keeper FROM (
                            SELECT jp.id AS keeper,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY jp.job_id
                                       ORDER BY
                                           CASE
                                               WHEN j.payment_id IS NOT NULL AND j.payment_id = jp.id
                                               THEN 0
                                               ELSE 1
                                           END,
                                           jp.created_at ASC,
                                           jp.id ASC
                                   ) AS rn
                            FROM job_payments jp
                            LEFT JOIN jobs j ON j.id = jp.job_id
                        ) AS ranked
                        WHERE rn = 1
                    )
                    """
                )
            )
    else:
        # Postgres: same keeper ordering via ctid-backed subquery.
        op.execute(
            sa.text(
                """
                DELETE FROM job_payments AS victim
                USING job_payments AS keeper
                LEFT JOIN jobs AS j ON j.id = keeper.job_id
                WHERE victim.job_id = keeper.job_id
                  AND victim.id <> keeper.id
                  AND keeper.id = (
                    SELECT jp.id
                    FROM job_payments jp
                    LEFT JOIN jobs j2 ON j2.id = jp.job_id
                    WHERE jp.job_id = victim.job_id
                    ORDER BY
                      CASE WHEN j2.payment_id IS NOT NULL AND j2.payment_id = jp.id THEN 0 ELSE 1 END,
                      jp.created_at ASC,
                      jp.id ASC
                    LIMIT 1
                  )
                """
            )
        )

    if _has_index(_OLD_INDEX) and not _has_index(_UNIQUE_INDEX):
        op.drop_index(_OLD_INDEX, table_name=_TABLE)
    if not _has_index(_UNIQUE_INDEX):
        op.create_index(_UNIQUE_INDEX, _TABLE, ["job_id"], unique=True)


def downgrade() -> None:
    if _has_index(_UNIQUE_INDEX):
        op.drop_index(_UNIQUE_INDEX, table_name=_TABLE)
    if not _has_index(_OLD_INDEX):
        op.create_index(_OLD_INDEX, _TABLE, ["job_id"], unique=False)
