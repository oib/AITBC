"""Bounded retention purge for ``AgentAuditLog`` rows (#3839).

``AgentAuditor.log_event`` writes one row per audited event and nothing ever
deleted them; each row carries ``event_data``/``previous_state``/``new_state``
JSON, so the table grew without bound. This sweeper deletes rows older than
``COORDINATOR_AUDIT_RETENTION_DAYS`` days while keeping rows flagged
``requires_investigation=True`` for review. Deletes run in batches with a
per-run cap so a large backlog cannot turn one sweep into a long lock.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger

from ....storage.db import get_engine
from .security import AgentAuditLog

logger = get_logger(__name__)

# Expected failure surface for the purge: filesystem/JSON, data-shape, runtime
# and SQLAlchemy session/commit errors. BaseExceptions still propagate
# (asyncio.CancelledError is re-raised explicitly).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    SQLAlchemyError,
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def sweeper_enabled() -> bool:
    """Retention purge is on by default and disabled only when explicitly turned off."""
    return os.getenv("COORDINATOR_AUDIT_RETENTION_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


class AuditLogRetentionSweeper:
    """Delete ``AgentAuditLog`` rows past the retention window, in bounded batches."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        retention_days: int | None = None,
        batch_size: int | None = None,
        max_per_run: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_AUDIT_RETENTION_INTERVAL_SECONDS", 3600)
        self.retention_days = (
            retention_days if retention_days is not None else _env_int("COORDINATOR_AUDIT_RETENTION_DAYS", 30)
        )
        self.batch_size = batch_size or _env_int("COORDINATOR_AUDIT_RETENTION_BATCH_SIZE", 1000)
        self.max_per_run = max_per_run or _env_int("COORDINATOR_AUDIT_RETENTION_MAX_PER_RUN", 10_000)
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def run_once(self) -> dict[str, int]:
        """One purge pass. Returns counts for logging and tests."""
        counts = {"deleted": 0, "failed": 0}
        if self.retention_days <= 0 or self.max_per_run <= 0:
            return counts
        # Stored timestamps are naive UTC (the column has no tz); compare in
        # the same frame.
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=self.retention_days)
        with self._session_factory() as session:
            while counts["deleted"] < self.max_per_run:
                limit = min(self.batch_size, self.max_per_run - counts["deleted"])
                try:
                    ids = list(
                        session.execute(
                            select(AgentAuditLog.id)
                            .where(
                                AgentAuditLog.timestamp < cutoff,
                                AgentAuditLog.requires_investigation == False,  # noqa: E712
                            )
                            .order_by(col(AgentAuditLog.timestamp))
                            .limit(limit)
                        )
                        .scalars()
                        .all()
                    )
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Audit log retention select failed: %s", e)
                    session.rollback()
                    break
                if not ids:
                    break
                try:
                    session.execute(delete(AgentAuditLog).where(col(AgentAuditLog.id).in_(ids)))
                    session.commit()
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Audit log retention delete failed: %s", e)
                    session.rollback()
                    break
                counts["deleted"] += len(ids)
        logger.debug(
            "Audit log retention complete: deleted=%s failed=%s retention_days=%s",
            counts["deleted"],
            counts["failed"],
            self.retention_days,
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Audit log retention sweeper started: interval=%ss retention_days=%s batch=%s max_per_run=%s",
            self.interval_seconds,
            self.retention_days,
            self.batch_size,
            self.max_per_run,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                (await run_in_threadpool(self.run_once))
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Audit log retention sweep failed: %s", e)


__all__ = ["AuditLogRetentionSweeper", "sweeper_enabled"]
