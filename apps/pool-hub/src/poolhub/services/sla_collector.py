"""
SLA Metrics Collection Service for Pool-Hub
Collects and tracks SLA metrics for miners including uptime, response time, job completion rate, and capacity availability.
"""

import asyncio
import contextlib
import math
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, desc, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

from ..models import (
    CapacitySnapshot,
    Feedback,
    MatchRequest,
    MatchResult,
    Miner,
    MinerStatus,
    SLAMetric,
    SLAViolation,
)
from ..settings import settings

logger = get_logger(__name__)

# Expected operational failure surface: DB session work plus the
# data-shape errors metric math over stored rows can raise.
_OPS_ERRORS = (
    SQLAlchemyError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
)


def _as_utc(dt: datetime) -> datetime:
    """Normalize a possibly-naive datetime to aware UTC.

    SQLite drops tzinfo on DateTime(timezone=True) round-trips; Postgres keeps
    it. Treat naive values as already-UTC rather than crashing the loop.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# Miners heartbeat every 15s (apps/miner/production_miner.py HEARTBEAT_INTERVAL).
# Uptime stays 100% through a grace window of ~4 missed beats, then decays
# linearly to 0% at DEAD — without the grace, a single late beat (>15s) reads
# as <95% and every healthy miner flaps in and out of violation each cycle.
_HEARTBEAT_GRACE_SECONDS = 60.0
_HEARTBEAT_DEAD_SECONDS = 300.0


def _uptime_from_heartbeat_age(age_seconds: float) -> float:
    if age_seconds <= _HEARTBEAT_GRACE_SECONDS:
        return 100.0
    if age_seconds >= _HEARTBEAT_DEAD_SECONDS:
        return 0.0
    span = _HEARTBEAT_DEAD_SECONDS - _HEARTBEAT_GRACE_SECONDS
    return max(0.0, min(100.0, (_HEARTBEAT_DEAD_SECONDS - age_seconds) / span * 100.0))


def _last_contact_at(miner: Miner, status: MinerStatus | None) -> datetime | None:
    """Most recent contact this pool-hub saw from a miner (#3224).

    Registration stamps ``Miner.last_seen_at``; heartbeats and status updates
    move it (and ``MinerStatus.last_heartbeat_at``) forward. A miner that
    heartbeats only a *different* pool-hub has both fields frozen at whatever
    this hub last saw — which is exactly the stale-row case the audit hit.
    """
    latest: datetime | None = None
    candidates = [miner.last_seen_at]
    if status is not None:
        candidates.append(status.last_heartbeat_at)
    for value in candidates:
        if value is None:
            continue
        aware = _as_utc(value)
        if latest is None or aware > latest:
            latest = aware
    return latest


# #1402 (POOLHUB-SLA-1), operator ruling Option B — server-side sanity bounds
# on the self-reported response-time leg. MatchResult.eta_ms is copied from
# the miner's own heartbeat latency (match.py), so each sample is clamped to
# [0, ceiling] before averaging and out-of-range samples are counted and
# flagged in the metric metadata. The ceiling mirrors the heartbeat schema's
# MAX_HEARTBEAT_LATENCY_MS (10 minutes): pool-hub has no dispatch-timeout
# setting, and anything a miner could legitimately report cannot exceed it.
_RESPONSE_TIME_SAMPLE_MAX_MS = 600_000.0


def _bounded_response_times(values: Iterable[int | float]) -> tuple[list[float], int]:
    """Clamp self-reported response-time samples to [0, ceiling].

    Returns ``(bounded_values, outlier_count)``. Negative and over-ceiling
    samples are clamped into [0, ceiling]; non-finite samples clamp to the
    ceiling (garbage must not read as a perfect score). All outliers are
    counted so the metric metadata can flag how much of the average was
    clamped rather than measured.
    """
    bounded: list[float] = []
    outliers = 0
    for raw in values:
        value = float(raw)
        if not math.isfinite(value):
            # Garbage self-report: clamp to the ceiling, never to 0 — an
            # unmeasurable latency must not read as a perfect response time.
            outliers += 1
            bounded.append(_RESPONSE_TIME_SAMPLE_MAX_MS)
            continue
        if value < 0.0 or value > _RESPONSE_TIME_SAMPLE_MAX_MS:
            outliers += 1
            value = min(max(value, 0.0), _RESPONSE_TIME_SAMPLE_MAX_MS)
        bounded.append(value)
    return bounded, outliers


class SLACollector:
    """Service for collecting and tracking SLA metrics for miners"""

    # V23-46: annotated AsyncSession, not Session. Every call site passes one
    # (app/routers/sla.py, tests/conftest.py) and every use here is `await`ed --
    # the sync annotation is what forced the `# type: ignore[misc]` on each of them.
    def __init__(self, db: AsyncSession, sla_thresholds: dict[str, float] | None = None):
        self.db = db
        # #3223: thresholds come from Settings.sla_thresholds
        # (POOLHUB_SLA_THRESHOLDS) — this used to be a second hard-coded copy
        # the env var could never reach.
        self.sla_thresholds = dict(sla_thresholds) if sla_thresholds is not None else dict(settings.sla_thresholds)

    async def record_sla_metric(
        self, miner_id: str, metric_type: str, metric_value: float, metadata: dict[str, str] | None = None
    ) -> SLAMetric:
        """Record an SLA metric for a miner"""
        threshold = self.sla_thresholds.get(metric_type, 100.0)
        is_violation = self._check_violation(metric_type, metric_value, threshold)
        sla_metric = SLAMetric(
            miner_id=miner_id,
            metric_type=metric_type,
            metric_value=metric_value,
            threshold=threshold,
            is_violation=is_violation,
            timestamp=datetime.now(UTC),
            meta_data=metadata or {},
        )
        self.db.add(sla_metric)
        await self.db.commit()
        open_stmt = select(SLAViolation).where(
            SLAViolation.miner_id == miner_id,
            SLAViolation.violation_type == metric_type,
            SLAViolation.resolved_at.is_(None),
        )
        open_violation = (await self.db.execute(open_stmt)).scalar_one_or_none()
        if is_violation:
            if open_violation is None:
                await self._record_violation(miner_id, metric_type, metric_value, threshold, metadata)
        elif open_violation is not None:
            open_violation.resolved_at = datetime.now(UTC)
            await self.db.commit()
        logger.info(
            "Recorded SLA metric: miner=%s, type=%s, value=%s, violation=%s", miner_id, metric_type, metric_value, is_violation
        )
        return sla_metric

    async def collect_miner_uptime(self, miner_id: str) -> float:
        """Calculate miner uptime percentage based on heartbeat intervals"""
        stmt = select(MinerStatus).where(MinerStatus.miner_id == miner_id)
        miner_status = (await self.db.execute(stmt)).scalar_one_or_none()
        if not miner_status:
            return 0.0
        if miner_status.last_heartbeat_at:
            age = (datetime.now(UTC) - _as_utc(miner_status.last_heartbeat_at)).total_seconds()
            uptime_pct = _uptime_from_heartbeat_age(age)
        else:
            uptime_pct = 0.0
        miner_status.uptime_pct = uptime_pct
        await self.db.commit()
        await self.record_sla_metric(miner_id, "uptime_pct", uptime_pct, {"method": "heartbeat_based"})
        return uptime_pct

    async def collect_response_time(self, miner_id: str) -> float | None:
        """Calculate average response time for a miner from match results"""
        stmt = select(MatchResult).where(MatchResult.miner_id == miner_id).order_by(desc(MatchResult.created_at)).limit(100)
        results = (await self.db.execute(stmt)).scalars().all()
        if not results:
            return None
        response_times = [r.eta_ms for r in results if r.eta_ms is not None]
        if not response_times:
            return None
        bounded_times, outliers = _bounded_response_times(response_times)
        avg_response_time: float = sum(bounded_times) / len(bounded_times)
        metadata = {
            "method": "match_results",
            # #1402: eta_ms is the miner's self-reported heartbeat latency —
            # the measured entity supplies the measurement, so consumers must
            # be able to discount this leg (operator ruling: Option B bounds).
            "source": "miner_self_reported",
            "sample_size": str(len(bounded_times)),
        }
        if outliers:
            metadata["outliers_clamped"] = str(outliers)
        await self.record_sla_metric(miner_id, "response_time_ms", avg_response_time, metadata)
        return avg_response_time

    async def collect_completion_rate(self, miner_id: str) -> float | None:
        """Calculate job completion rate for a miner from feedback"""
        stmt = (
            select(Feedback)
            .where(Feedback.miner_id == miner_id)
            .where(Feedback.created_at >= datetime.now(UTC) - timedelta(days=7))
            .order_by(Feedback.created_at.desc())
            .limit(100)
        )
        feedback_records = (await self.db.execute(stmt)).scalars().all()
        if not feedback_records:
            return None
        successful = sum(1 for f in feedback_records if f.outcome == "success")
        completion_rate = successful / len(feedback_records) * 100.0
        await self.record_sla_metric(
            miner_id, "completion_rate_pct", completion_rate, {"method": "feedback", "sample_size": str(len(feedback_records))}
        )
        return completion_rate

    async def collect_capacity_availability(self) -> dict[str, Any]:
        """Collect capacity availability metrics across all miners.

        #3224: only miners with recent contact count. Registration creates a
        MinerStatus row for every miner ever registered, so the old query
        counted never-seen and long-silent miners as available capacity —
        and summed max_parallel over ALL Miner rows regardless of status.
        """
        stmt = select(MinerStatus, Miner).join(Miner, Miner.miner_id == MinerStatus.miner_id)
        rows = (await self.db.execute(stmt)).all()
        if not rows:
            return {"total_miners": 0, "active_miners": 0, "capacity_availability_pct": 0.0}
        retire_before = datetime.now(UTC) - timedelta(hours=settings.sla_silent_retirement_hours)
        fresh = [(ms, m) for ms, m in rows if (c := _last_contact_at(m, ms)) is not None and c >= retire_before]
        if not fresh:
            return {"total_miners": 0, "active_miners": 0, "capacity_availability_pct": 0.0}
        total_miners = len(fresh)
        active_miners = sum(1 for ms, _m in fresh if not ms.busy)
        capacity_availability_pct = active_miners / total_miners * 100.0
        snapshot = CapacitySnapshot(
            total_miners=total_miners,
            active_miners=active_miners,
            total_parallel_capacity=sum(m.max_parallel for _ms, m in fresh),
            total_queue_length=sum(ms.queue_len for ms, _m in fresh),
            capacity_utilization_pct=100.0 - capacity_availability_pct,
            # #1395 residual: there is no forecast engine — the previous
            # hardcoded forecast_capacity=total_miners / "stable" /
            # "Capacity within normal range" were fabricated values persisted
            # into every snapshot and served by GET /capacity/snapshots. The
            # columns are non-nullable, so write explicit not-available
            # sentinels until the schema allows NULL (design note on #1395).
            forecast_capacity=-1,
            recommended_scaling="unavailable",
            scaling_reason="capacity forecasting not implemented (#1395); snapshot carries measured fields only",
            timestamp=datetime.now(UTC),
            meta_data={"method": "real_time_collection", "forecast": "not_implemented"},
        )
        self.db.add(snapshot)
        await self.db.commit()
        logger.info(
            "Capacity snapshot: total=%s, active=%s, availability=%.1f%%",
            total_miners,
            active_miners,
            capacity_availability_pct,
        )
        return {
            "total_miners": total_miners,
            "active_miners": active_miners,
            "capacity_availability_pct": capacity_availability_pct,
        }

    async def collect_all_miner_metrics(self) -> dict[str, Any]:
        """Collect all SLA metrics for all miners.

        Uses batched queries (O(1) round trips) instead of per-miner loops:
        1. Fetch all miner statuses in one query.
        2. Fetch recent match results for all miners in one query.
        3. Fetch recent feedback for all miners in one query.
        Then aggregate in Python.

        Every pass also runs the retention sweep (#3225) — collection is the
        only path that grows these tables, so it is the only path that needs
        to bound them.
        """
        retention_deleted = await self.purge_expired_sla_data()
        miners = (await self.db.execute(select(Miner))).scalars().all()
        miner_ids = [m.miner_id for m in miners]
        results: dict[str, Any] = {
            "miners_processed": 0,
            "metrics_collected": [],
            "violations_detected": 0,
            "retention_deleted": retention_deleted,
        }
        if not miner_ids:
            results["capacity"] = await self.collect_capacity_availability()
            results["violations_detected"] = 0
            return results

        now = datetime.now(UTC)
        week_ago = now - timedelta(days=7)

        # Batch 1: all miner statuses (for uptime)
        status_map: dict[str, MinerStatus] = {
            ms.miner_id: ms
            for ms in (await self.db.execute(select(MinerStatus).where(MinerStatus.miner_id.in_(miner_ids)))).scalars().all()
        }

        # #3224: split scored miners from silent ones — a miner whose most
        # recent contact is older than sla_silent_retirement_hours (or that
        # this hub never saw heartbeat) cannot be meaningfully scored.
        retire_before = now - timedelta(hours=settings.sla_silent_retirement_hours)
        active_ids, silent_ids = self._split_active_silent(miners, status_map, retire_before)
        results["miners_excluded_silent"] = len(silent_ids)
        if silent_ids:
            results["silent_miners"] = silent_ids

        # Batch 2: recent match results for all miners (for response time).
        # #3217: the per-miner cap runs in SQL — anonymous POST /v1/match
        # grows match_results without bound, so materialising the whole
        # week window as ORM objects is an O(table) memory spike every pass.
        match_results = await self._recent_per_miner(
            MatchResult, MatchResult.miner_id, MatchResult.created_at, active_ids, week_ago
        )
        # Group by miner_id (each list is already the newest <=100, newest-first)
        match_by_miner: dict[str, list[MatchResult]] = {}
        for mr in match_results:
            match_by_miner.setdefault(mr.miner_id, []).append(mr)

        # Batch 3: recent feedback for all miners (for completion rate)
        feedback_records = await self._recent_per_miner(Feedback, Feedback.miner_id, Feedback.created_at, active_ids, week_ago)
        feedback_by_miner: dict[str, list[Feedback]] = {}
        for fb in feedback_records:
            feedback_by_miner.setdefault(fb.miner_id, []).append(fb)

        # Currently-open violations, keyed (miner_id, violation_type): a metric
        # below threshold opens one violation only when none is open, and a
        # recovered metric resolves it. Without this, every collection pass
        # would append a fresh violation row for a persisting breach.
        open_violations: dict[tuple[str, str], SLAViolation] = {
            (v.miner_id, v.violation_type): v
            for v in (await self.db.execute(select(SLAViolation).where(SLAViolation.resolved_at.is_(None)))).scalars().all()
        }
        violation_counts = {"opened": 0, "resolved": 0}

        # Aggregate in Python (no further DB round trips)
        for miner_id in active_ids:
            try:
                entry = self._collect_one_miner(
                    miner_id, now, status_map, match_by_miner, feedback_by_miner, open_violations, violation_counts
                )
                results["metrics_collected"].append(entry)
                results["miners_processed"] += 1
            except _OPS_ERRORS as e:
                logger.error("Failed to collect metrics for miner %s: %s", miner_id, e)

        # #3224: silent miners get no new metrics, so their open violations
        # would otherwise stay open forever — the permanent-'critical' bug.
        self._resolve_silent_violations(silent_ids, open_violations, now, violation_counts)

        # Single commit for uptime updates, metric rows, and violation changes
        await self.db.commit()

        capacity = await self.collect_capacity_availability()
        results["capacity"] = capacity
        results["violations_detected"] = violation_counts["opened"]
        results["violations_resolved"] = violation_counts["resolved"]
        logger.info(
            "SLA collection complete: processed=%s, violations_opened=%s, violations_resolved=%s",
            results["miners_processed"],
            violation_counts["opened"],
            violation_counts["resolved"],
        )
        return results

    async def _recent_per_miner(
        self,
        model: Any,
        miner_col: Any,
        ts_col: Any,
        miner_ids: Sequence[str],
        cutoff: datetime,
        *,
        limit: int = 100,
    ) -> Sequence[Any]:
        """Newest ``limit`` rows per miner since ``cutoff``, capped in SQL.

        #3217: ROW_NUMBER() OVER (PARTITION BY miner ...) keeps the week-window
        scan from materialising every row anonymous /v1/match traffic writes.
        Rows come back newest-first overall; each miner's slice is newest-first.
        """
        rn = func.row_number().over(partition_by=miner_col, order_by=desc(ts_col)).label("rn")
        subq = select(model.id.label("row_id"), rn).where(miner_col.in_(miner_ids)).where(ts_col >= cutoff).subquery()
        stmt = select(model).join(subq, model.id == subq.c.row_id).where(subq.c.rn <= limit).order_by(desc(ts_col))
        return (await self.db.execute(stmt)).scalars().all()

    @staticmethod
    def _split_active_silent(
        miners: Sequence[Miner],
        status_map: dict[str, MinerStatus],
        retire_before: datetime,
    ) -> tuple[list[str], list[str]]:
        """Partition miner ids into (recently-contacted, silent) at
        ``retire_before`` — #3224."""
        active_ids: list[str] = []
        silent_ids: list[str] = []
        for m in miners:
            contact = _last_contact_at(m, status_map.get(m.miner_id))
            if contact is not None and contact >= retire_before:
                active_ids.append(m.miner_id)
            else:
                silent_ids.append(m.miner_id)
        return active_ids, silent_ids

    @staticmethod
    def _resolve_silent_violations(
        silent_ids: list[str],
        open_violations: dict[tuple[str, str], SLAViolation],
        now: datetime,
        violation_counts: dict[str, int],
    ) -> None:
        """Resolve open violations belonging to silent miners (#3224).

        Silent miners get no new metrics, so their violations would stay
        open forever — the permanent-'critical' bug. They are marked
        ``resolved_reason=miner_silent_retirement``; a returning miner that
        breaches again opens a fresh violation on its next scored pass.
        """
        silent_set = set(silent_ids)
        for (mid, _vtype), violation in open_violations.items():
            if mid in silent_set and violation.resolved_at is None:
                violation.resolved_at = now
                violation.meta_data = {**(violation.meta_data or {}), "resolved_reason": "miner_silent_retirement"}
                violation_counts["resolved"] += 1

    def _collect_one_miner(
        self,
        miner_id: str,
        now: datetime,
        status_map: dict[str, MinerStatus],
        match_by_miner: dict[str, list[MatchResult]],
        feedback_by_miner: dict[str, list[Feedback]],
        open_violations: dict[tuple[str, str], SLAViolation],
        violation_counts: dict[str, int],
    ) -> dict[str, Any]:
        """Aggregate one miner's metrics and persist SLAMetric/violation rows.

        Returns the ``metrics_collected`` entry for this miner. Violation
        counters are accumulated in ``violation_counts`` so a mid-miner failure
        keeps the same counts the inline loop would have produced.
        """
        # Uptime from status
        uptime = self._compute_uptime_from_status(status_map.get(miner_id))
        ms = status_map.get(miner_id)
        if ms:
            ms.uptime_pct = uptime

        # Response time from match results — same self-reported bounds as
        # collect_response_time (#1402 Option B): clamp each eta_ms sample to
        # [0, ceiling] and count outliers for the metric metadata.
        mrs = match_by_miner.get(miner_id, [])
        raw_times = [r.eta_ms for r in mrs if r.eta_ms is not None]
        bounded_times, response_outliers = _bounded_response_times(raw_times)
        response_time: float | None = sum(bounded_times) / len(bounded_times) if bounded_times else None

        # Completion rate from feedback
        fbs = feedback_by_miner.get(miner_id, [])
        completion_rate: float | None = None
        if fbs:
            successful = sum(1 for f in fbs if f.outcome == "success")
            completion_rate = successful / len(fbs) * 100.0

        # Persist SLAMetric rows — the batched path used to compute
        # values into `results` without ever writing sla_metrics, so
        # /v1/sla/* stayed empty even with the scheduler enabled.
        response_metadata: dict[str, str] = {}
        if response_outliers:
            response_metadata["outliers_clamped"] = str(response_outliers)
        for metric_type, value in (
            ("uptime_pct", uptime),
            ("response_time_ms", response_time),
            ("completion_rate_pct", completion_rate),
        ):
            self._persist_batched_metric(
                miner_id,
                metric_type,
                value,
                now,
                open_violations,
                violation_counts,
                extra_metadata=response_metadata if metric_type == "response_time_ms" else None,
            )

        return {
            "miner_id": miner_id,
            "uptime_pct": uptime,
            "response_time_ms": response_time,
            "completion_rate_pct": completion_rate,
        }

    def _persist_batched_metric(
        self,
        miner_id: str,
        metric_type: str,
        value: float | None,
        now: datetime,
        open_violations: dict[tuple[str, str], SLAViolation],
        violation_counts: dict[str, int],
        extra_metadata: dict[str, str] | None = None,
    ) -> None:
        """Add one SLAMetric row and open/resolve its violation in place."""
        if value is None:
            return
        threshold = self.sla_thresholds.get(metric_type, 100.0)
        is_violation = self._check_violation(metric_type, value, threshold)
        # #1402: response_time_ms derives from the miner's self-reported
        # heartbeat latency — label the provenance so dashboards and penalty
        # logic can discount the self-measured leg (Option B ruling).
        meta_data = {"method": "collect_all"}
        if metric_type == "response_time_ms":
            meta_data["source"] = "miner_self_reported"
        if extra_metadata:
            meta_data.update(extra_metadata)
        self.db.add(
            SLAMetric(
                miner_id=miner_id,
                metric_type=metric_type,
                metric_value=value,
                threshold=threshold,
                is_violation=is_violation,
                timestamp=now,
                meta_data=meta_data,
            )
        )
        key = (miner_id, metric_type)
        if is_violation and key not in open_violations:
            violation = SLAViolation(
                miner_id=miner_id,
                violation_type=metric_type,
                severity=self._violation_severity(metric_type, value, threshold),
                metric_value=value,
                threshold=threshold,
                created_at=now,
                meta_data=meta_data,
            )
            self.db.add(violation)
            open_violations[key] = violation
            violation_counts["opened"] += 1
        elif not is_violation and key in open_violations:
            open_violations[key].resolved_at = now
            violation_counts["resolved"] += 1

    @staticmethod
    def _compute_uptime_from_status(status: MinerStatus | None) -> float:
        """Compute uptime percentage from a MinerStatus record (no DB access)."""
        if not status or not status.last_heartbeat_at:
            return 0.0
        age = (datetime.now(UTC) - _as_utc(status.last_heartbeat_at)).total_seconds()
        return _uptime_from_heartbeat_age(age)

    async def get_sla_metrics(self, miner_id: str | None = None, hours: int = 24, limit: int | None = None) -> list[SLAMetric]:
        """Get SLA metrics for a miner or all miners.

        ``limit`` caps the rows returned (most recent first); ``None`` leaves
        the query unbounded for internal callers.
        """
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        stmt = select(SLAMetric).where(SLAMetric.timestamp >= cutoff)
        if miner_id:
            stmt = stmt.where(SLAMetric.miner_id == miner_id)
        stmt = stmt.order_by(desc(SLAMetric.timestamp))
        if limit is not None:
            stmt = stmt.limit(limit)
        return list((await self.db.execute(stmt)).scalars().all())

    async def get_sla_violations(
        self, miner_id: str | None = None, resolved: bool = False, limit: int | None = None
    ) -> list[SLAViolation]:
        """Get SLA violations for a miner or all miners.

        ``resolved=True`` otherwise returns the entire violation history —
        ``limit`` bounds the read (most recent first); ``None`` is unbounded.
        """
        stmt = select(SLAViolation)
        if miner_id:
            stmt = stmt.where(SLAViolation.miner_id == miner_id)
        if resolved:
            # is_not, not isnot_ (V23-97).  SQLAlchemy spells this `is_not` (with the
            # legacy alias `isnot`); `isnot_` is not an operator on any column, so this
            # line raised AttributeError before it could build a statement.
            stmt = stmt.where(SLAViolation.resolved_at.is_not(None))
        else:
            stmt = stmt.where(SLAViolation.resolved_at.is_(None))
        stmt = stmt.order_by(desc(SLAViolation.created_at))
        if limit is not None:
            stmt = stmt.limit(limit)
        return list((await self.db.execute(stmt)).scalars().all())

    async def count_open_violations_by_severity(self) -> dict[str, int]:
        """Open-violation counts grouped by severity — COUNT query only (#3225)."""
        stmt = (
            select(SLAViolation.severity, func.count())
            .where(SLAViolation.resolved_at.is_(None))
            .group_by(SLAViolation.severity)
        )
        return {severity: int(n) for severity, n in (await self.db.execute(stmt)).all()}

    async def count_sla_metrics_since(self, hours: int = 1) -> int:
        """Number of sla_metrics rows in the last ``hours`` — COUNT only (#3225)."""
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        stmt = select(func.count()).select_from(SLAMetric).where(SLAMetric.timestamp >= cutoff)
        return int((await self.db.execute(stmt)).scalar_one())

    async def purge_expired_sla_data(self) -> dict[str, int]:
        """Delete SLA rows past their retention windows (#3225).

        sla_metrics and capacity_snapshots age out by timestamp;
        sla_violations only once resolved — an open violation is live state,
        never garbage. Deletes run in bounded batches so a first sweep over a
        large backlog does not hold one giant transaction.
        """
        now = datetime.now(UTC)
        deleted = {
            "sla_metrics": await self._purge_batch(
                SLAMetric,
                SLAMetric.timestamp,
                now - timedelta(days=settings.sla_metrics_retention_days),
            ),
            "sla_violations": await self._purge_batch(
                SLAViolation,
                SLAViolation.created_at,
                now - timedelta(days=settings.sla_resolved_violations_retention_days),
                extra=SLAViolation.resolved_at.is_not(None),
            ),
            "capacity_snapshots": await self._purge_batch(
                CapacitySnapshot,
                CapacitySnapshot.timestamp,
                now - timedelta(days=settings.capacity_snapshots_retention_days),
            ),
            # #3217: anonymous /v1/match writes match_requests/match_results
            # with no retention — bound them here. Results purge before
            # requests so no child row outlives its parent window.
            "match_results": await self._purge_batch(
                MatchResult,
                MatchResult.created_at,
                now - timedelta(days=settings.match_data_retention_days),
            ),
            "match_requests": await self._purge_batch(
                MatchRequest,
                MatchRequest.created_at,
                now - timedelta(days=settings.match_data_retention_days),
            ),
        }
        if any(deleted.values()):
            await self.db.commit()
            logger.info("SLA retention sweep deleted rows: %s", deleted)
        return deleted

    async def _purge_batch(
        self,
        model: Any,
        ts_col: Any,
        cutoff: datetime,
        *,
        extra: Any = None,
    ) -> int:
        """Delete up to ``sla_retention_batch_size`` rows per statement until
        none remain past ``cutoff``; returns the total deleted."""
        total = 0
        while True:
            stmt = select(model.id).where(ts_col < cutoff)
            if extra is not None:
                stmt = stmt.where(extra)
            stmt = stmt.limit(settings.sla_retention_batch_size)
            ids = (await self.db.execute(stmt)).scalars().all()
            if not ids:
                break
            await self.db.execute(delete(model).where(model.id.in_(ids)))
            # #3898: commit per batch — without it the whole retention sweep
            # ran as one transaction holding locks until the final commit.
            await self.db.commit()
            total += len(ids)
        return total

    def _check_violation(self, metric_type: str, value: float, threshold: float) -> bool:
        """Check if a metric value violates its SLA threshold"""
        if metric_type in ["uptime_pct", "completion_rate_pct", "capacity_availability_pct"]:
            return value < threshold
        elif metric_type in ["response_time_ms"]:
            return value > threshold
        return False

    @staticmethod
    def _violation_severity(metric_type: str, metric_value: float, threshold: float) -> str:
        """Severity for a violating metric — shared by the single-metric and
        batched collection paths."""
        if metric_type in ["uptime_pct", "completion_rate_pct"]:
            return "critical" if metric_value < threshold * 0.8 else "high"
        elif metric_type == "response_time_ms":
            return "critical" if metric_value > threshold * 2 else "high"
        return "medium"

    async def _record_violation(
        self, miner_id: str, metric_type: str, metric_value: float, threshold: float, metadata: dict[str, str] | None = None
    ) -> SLAViolation:
        """Record an SLA violation"""
        severity = self._violation_severity(metric_type, metric_value, threshold)
        violation = SLAViolation(
            miner_id=miner_id,
            violation_type=metric_type,
            severity=severity,
            metric_value=metric_value,
            threshold=threshold,
            violation_duration_ms=None,
            created_at=datetime.now(UTC),
            meta_data=metadata or {},
        )
        self.db.add(violation)
        await self.db.commit()
        logger.warning(
            "SLA violation recorded: miner=%s, type=%s, severity=%s, value=%s, threshold=%s",
            miner_id,
            metric_type,
            severity,
            metric_value,
            threshold,
        )
        return violation


class SLACollectorScheduler:
    """Scheduler for automated SLA metric collection.

    Takes a session *factory*, not an :class:`SLACollector` (V23-101): a loop that
    runs for the lifetime of the process opens a session per pass rather than
    holding one -- and the pooled connection behind it -- open indefinitely.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self.session_factory = session_factory
        self.logger = get_logger(__name__)
        self.running = False
        self._task: asyncio.Task[Any] | None = None

    async def start(self, collection_interval_seconds: int = 300) -> None:
        """Start the SLA collection scheduler"""
        if self.running:
            return
        self.running = True
        self._task = create_task_with_logging(self._collection_loop(collection_interval_seconds), name="sla_collection_loop")
        self.logger.info("SLA Collector scheduler started (every %ss)", collection_interval_seconds)

    async def stop(self) -> None:
        """Stop the SLA collection scheduler and await the loop's exit.

        Clearing ``running`` alone left the task parked in ``asyncio.sleep`` for
        up to a full interval, so shutdown returned with it still pending.
        """
        self.running = False
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.logger.info("SLA Collector scheduler stopped")

    async def _collection_loop(self, interval_seconds: int) -> None:
        """Background task that collects SLA metrics periodically"""
        while self.running:
            try:
                async with self.session_factory() as session:
                    await SLACollector(session).collect_all_miner_metrics()
                await asyncio.sleep(interval_seconds)
            except _OPS_ERRORS as e:
                self.logger.error("Error in SLA collection loop: %s", e)
                await asyncio.sleep(60)
