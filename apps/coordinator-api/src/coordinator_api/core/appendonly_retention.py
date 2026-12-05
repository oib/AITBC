"""Bounded retention for coordinator append-only tables (#3911 MEM-DORMANT-UNBOUNDED-1, #4211).

A set of coordinator tables are append-only by design but had no deletion
path: PHIAccessLog/ConsentRecord, PricingHistory/PricingAuditLog,
ReputationEvent, RewardEvent, MarketMetric, EdgeGPUMetrics,
AgentExecution/AgentStepExecution and JobReceipt. This sweeper deletes rows
older than a per-table retention window in bounded batches, following the
``AuditLogRetentionSweeper`` (#3839) pattern.

Retention defaults are a deliberate per-table decision (#4211), not a
blanket "dormant today" premise — most of these tables have live write
paths today, so their purge defaults are OFF (``0``) until an owner sets a
window per table via ``COORDINATOR_RETENTION_<KEY>_DAYS``:

* ``JOB_RECEIPTS`` — written on every job completion; live.
* ``REPUTATION_EVENTS`` — the durable audit trail per #3863; kept
  indefinitely until a window is decided.
* ``REWARD_EVENTS``, ``MARKET_METRICS``, ``EDGE_GPU_METRICS``,
  ``AGENT_EXECUTIONS``, ``AGENT_STEP_EXECUTIONS``,
  ``PRICING_HISTORY``, ``PRICING_AUDIT_LOG`` — live write paths (mounted
  routers / collectors); off pending an owner decision.
* ``PHI_ACCESS_LOG`` / ``CONSENT_RECORD`` — the only tables with an
  active window: HIPAA-style 6-year access-log retention, and consent kept
  the same 6 years after expiry so the consent record never expires before
  the access log it governs. Set the env var to 0 to disable a purge —
  that is a compliance decision, not a code default.

``ChainParameterHistory`` is deliberately NOT covered: it is consensus
replay data — a node replaying history must see the parameter value in
force at each height, so it is archived with the chain, not purged here.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any

from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger

from ..storage.db import get_engine

logger = get_logger(__name__)

_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    SQLAlchemyError,
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def sweeper_enabled() -> bool:
    """Append-only retention is on by default; disable explicitly per deployment."""
    return os.getenv("COORDINATOR_APPENDONLY_RETENTION_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class _TableSpec:
    """One purge target: model import path, timestamp column, retention."""

    key: str
    module: str
    model: str
    timestamp_attr: str
    default_retention_days: int
    # When set, rows are only eligible once this nullable timestamp column is
    # non-NULL and older than the cutoff (e.g. consent expiry, not creation).
    require_timestamp_nonnull: bool = False


# Retention defaults are per-table decisions (#4211): 0 disables the purge
# until an owner sets COORDINATOR_RETENTION_<KEY>_DAYS. Only the HIPAA
# tables carry an active window — every other table has a live write path
# today, so deleting on a guessed window was the bug.
_TABLE_SPECS: tuple[_TableSpec, ...] = (
    _TableSpec(
        "PHI_ACCESS_LOG",
        "coordinator_api.contexts.compliance.hipaa",
        "PHIAccessLog",
        "created_at",
        2190,  # ~6 years — HIPAA-style access-log retention; 0 disables
    ),
    _TableSpec(
        "CONSENT_RECORD",
        "coordinator_api.contexts.compliance.hipaa",
        "ConsentRecord",
        "expires_at",
        2190,  # aligned with the PHI log window — consent outlives its access log
        require_timestamp_nonnull=True,  # only consent that actually expired
    ),
    _TableSpec(
        "PRICING_HISTORY",
        "coordinator_api.contexts.trading.domain.pricing_models",
        "PricingHistory",
        "timestamp",
        0,  # live via the trading router — off until an owner sets a window
    ),
    _TableSpec(
        "PRICING_AUDIT_LOG",
        "coordinator_api.contexts.trading.domain.pricing_models",
        "PricingAuditLog",
        "timestamp",
        0,  # audit trail on a live path — off until an owner sets a window
    ),
    _TableSpec(
        "REPUTATION_EVENTS",
        "coordinator_api.contexts.reputation.domain.reputation",
        "ReputationEvent",
        "occurred_at",
        0,  # durable audit trail (#3863) — kept until an owner sets a window
    ),
    _TableSpec(
        "REWARD_EVENTS",
        "coordinator_api.contexts.rewards.domain.rewards",
        "RewardEvent",
        "occurred_at",
        0,  # live via the rewards router — off until an owner sets a window
    ),
    _TableSpec(
        "MARKET_METRICS",
        "coordinator_api.contexts.analytics.domain.analytics",
        "MarketMetric",
        "recorded_at",
        0,  # live via the analytics collectors — off until an owner sets a window
    ),
    _TableSpec(
        "EDGE_GPU_METRICS",
        "coordinator_api.contexts.edge_gpu.domain.gpu_models",
        "EdgeGPUMetrics",
        "timestamp",
        0,  # POST /metrics is live — off until an owner sets a window
    ),
    _TableSpec(
        "AGENT_EXECUTIONS",
        "coordinator_api.contexts.agent_coordination.domain.agent",
        "AgentExecution",
        "created_at",
        0,  # live via the agent orchestrator — off until an owner sets a window
    ),
    _TableSpec(
        "AGENT_STEP_EXECUTIONS",
        "coordinator_api.contexts.agent_coordination.domain.agent",
        "AgentStepExecution",
        "created_at",
        0,  # live via the agent orchestrator — off until an owner sets a window
    ),
    _TableSpec(
        "JOB_RECEIPTS",
        "coordinator_api.contexts.infrastructure.domain.job_receipt",
        "JobReceipt",
        "created_at",
        0,  # written on every job completion — off until an owner sets a window
    ),
)


def _load_model(spec: _TableSpec) -> Any | None:
    """Import one spec's model; None (with a warning) when unavailable."""
    try:
        module = import_module(spec.module)
        return getattr(module, spec.model)
    except _OPS_ERRORS as e:
        logger.warning("Append-only retention: cannot load %s.%s: %s", spec.module, spec.model, e)
        return None


class AppendOnlyRetentionSweeper:
    """Purge append-only rows past per-table retention, in bounded batches."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        batch_size: int | None = None,
        max_per_run: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_APPENDONLY_RETENTION_INTERVAL_SECONDS", 21600)
        self.batch_size = batch_size or _env_int("COORDINATOR_APPENDONLY_RETENTION_BATCH_SIZE", 1000)
        self.max_per_run = max_per_run or _env_int("COORDINATOR_APPENDONLY_RETENTION_MAX_PER_RUN", 50_000)
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _retention_days(self, spec: _TableSpec) -> int:
        return _env_int(f"COORDINATOR_RETENTION_{spec.key}_DAYS", spec.default_retention_days)

    def _purge_table(self, spec: _TableSpec, model: Any, cutoff: datetime) -> dict[str, int]:
        """One table's purge pass; per-table failures never stop the sweep."""
        counts = {"deleted": 0, "failed": 0}
        ts_col = getattr(model, spec.timestamp_attr)
        conditions = [col(ts_col) < cutoff]
        if spec.require_timestamp_nonnull:
            conditions.append(col(ts_col).is_not(None))
        with self._session_factory() as session:
            while counts["deleted"] < self.max_per_run:
                limit = min(self.batch_size, self.max_per_run - counts["deleted"])
                try:
                    ids = list(
                        session.execute(select(model.id).where(*conditions).order_by(col(ts_col)).limit(limit)).scalars().all()
                    )
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Append-only retention select failed for %s: %s", spec.key, e)
                    session.rollback()
                    break
                if not ids:
                    break
                try:
                    session.execute(delete(model).where(col(model.id).in_(ids)))
                    session.commit()
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Append-only retention delete failed for %s: %s", spec.key, e)
                    session.rollback()
                    break
                counts["deleted"] += len(ids)
        return counts

    def run_once(self) -> dict[str, dict[str, Any]]:
        """One sweep over every configured table. Returns per-table counts."""
        results: dict[str, dict[str, Any]] = {}
        # Stored timestamps are naive UTC (columns carry no tz); compare in
        # the same frame, matching AuditLogRetentionSweeper.
        now = datetime.now(UTC).replace(tzinfo=None)
        for spec in _TABLE_SPECS:
            retention_days = self._retention_days(spec)
            if retention_days <= 0:
                continue
            model = _load_model(spec)
            if model is None:
                results[spec.key] = {"deleted": 0, "failed": 1, "skipped": "unavailable"}
                continue
            cutoff = now - timedelta(days=retention_days)
            try:
                results[spec.key] = self._purge_table(spec, model, cutoff)
            except _OPS_ERRORS as e:
                results[spec.key] = {"deleted": 0, "failed": 1}
                logger.error("Append-only retention sweep failed for %s: %s", spec.key, e)
        total = sum(r.get("deleted", 0) for r in results.values())
        if total:
            logger.info("Append-only retention sweep deleted %s rows across %s tables", total, len(results))
        return results

    async def run_forever(self) -> None:
        logger.info(
            "Append-only retention sweeper started: interval=%ss batch=%s max_per_run=%s tables=%s",
            self.interval_seconds,
            self.batch_size,
            self.max_per_run,
            len(_TABLE_SPECS),
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                (await run_in_threadpool(self.run_once))
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Append-only retention sweep failed: %s", e)
