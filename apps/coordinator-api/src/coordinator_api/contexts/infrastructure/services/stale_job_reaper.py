"""Periodically expire abandoned QUEUED/RUNNING jobs (G3/G5 follow-up).

``JobService._ensure_not_expired`` already flips a job to ``EXPIRED`` once its
``expires_at`` has passed, but it is read-triggered only -- it runs inline when
something happens to fetch that specific job (a client polling status, a miner
touching it). A job nobody is polling any more (miner went dark, client stopped
checking) never gets that check re-run, so ``expires_at`` passing is invisible
to the rest of the system and the job sits ``RUNNING`` forever.

That silence has two downstream costs:
- ``StuckEscrowSweeper`` never sees the job (it only acts on already-terminal
  states), so its held escrow is never refunded.
- ``BondSlashSweeper`` keeps matching it every cycle forever, re-slashing the
  same continuous downtime incident instead of a single proportionate penalty.

This reaper proactively re-runs the existing, already-correct expiry
transition on a schedule, plus a second clause for jobs whose TTL has not
technically elapsed yet but whose assigned miner has been OFFLINE for a long
time (heartbeat-dead, but not yet TTL-expired).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select, update

from aitbc.aitbc_logging import get_logger

from ....storage.db import get_engine
from ..domain import Job, Miner
from .jobs import _close_unfunded_payment_on_expiry, _gpu_compute_rental_deadline
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)

# Expected failure surface for the reaper sweeps: filesystem/JSON,
# data-shape, runtime and SQLAlchemy session/commit errors. BaseExceptions
# still propagate (asyncio.CancelledError is re-raised explicitly).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    SQLAlchemyError,
)

_ACTIVE_STATES = {"QUEUED", "RUNNING"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def reaper_enabled() -> bool:
    """The reaper is on by default and disabled only when explicitly turned off."""
    return os.getenv("COORDINATOR_STALE_JOB_REAPER_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


def _to_utc(dt: datetime | None) -> datetime | None:
    """Make a datetime comparable with ``datetime.now(UTC)``."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _gpu_rental_window_open(job: Job, now: datetime) -> bool:
    """#2317: a RUNNING gpu_compute job inside its purchased rental window.

    ``expires_at`` is only the queue/submission deadline — it can pass while
    the rental (``started_at + duration + slack``) is still live, e.g. after a
    miner restart re-dispatched the job. Such rows must not be expired by
    either sweep; once the rental deadline itself passes the job is genuinely
    dead and normal expiry applies. Post-filtered in Python: the payload
    duration lives in JSON and the window math is dialect-portable only here.
    """
    if job.state != "RUNNING":
        return False
    payload = job.payload or {}
    if payload.get("type") != "gpu_compute":
        return False
    deadline = _gpu_compute_rental_deadline(job)
    # ``deadline`` is already tz-aware (built from ``started_at`` via
    # ``_to_utc``); comparing it to the aware ``now`` needs no second pass.
    return deadline is not None and deadline > now


class StaleJobReaper:
    """Expire abandoned QUEUED/RUNNING jobs so downstream sweepers can see them."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        miner_dead_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_STALE_JOB_REAPER_INTERVAL_SECONDS", 60)
        # A RUNNING job whose miner has been OFFLINE this long is treated as
        # abandoned even if its own TTL has not technically elapsed yet.
        self.miner_dead_seconds = miner_dead_seconds or _env_int("COORDINATOR_STALE_JOB_MINER_DEAD_SECONDS", 600)
        self.batch_size = batch_size or _env_int("COORDINATOR_STALE_JOB_REAPER_BATCH_SIZE", 100)
        self.dry_run = os.getenv("COORDINATOR_STALE_JOB_REAPER_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _find_ttl_expired(self, session: Any) -> list[Job]:
        """QUEUED/RUNNING jobs whose expires_at has already passed."""
        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = (
            select(Job)
            .where(col(Job.state).in_(_ACTIVE_STATES))
            .where(col(Job.expires_at).is_not(None))
            .where(col(Job.expires_at) < now)
        )
        # Page with OFFSET until a short page (#2811): _gpu_rental_window_open
        # filters in Python, so a single LIMIT batch lets a head of
        # window-open rows starve genuinely expired jobs behind them — the
        # same defect class #2699 fixed in the payment sweepers. The full
        # candidate list is materialized before any _expire mutation, so
        # OFFSET pages stay consistent.
        out: list[Job] = []
        offset = 0
        while True:
            page = list(session.execute(stmt.order_by(Job.id).offset(offset).limit(self.batch_size)).scalars().all())
            out.extend(page)
            if len(page) < self.batch_size:
                return out
            offset += self.batch_size

    def _find_miner_dead(self, session: Any) -> list[Job]:
        """RUNNING jobs whose assigned miner has been OFFLINE past the grace period.

        Covers jobs whose TTL is long (or far in the future) but whose miner is
        already known-dead -- pure TTL expiry alone would leave these stuck.
        """
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=self.miner_dead_seconds)
        stmt = (
            select(Job)
            .join(Miner, col(Job.assigned_miner_id) == Miner.id)
            .where(Job.state == "RUNNING")
            .where(Miner.status == "OFFLINE")
            .where(col(Miner.last_heartbeat) < cutoff)
        )
        # Same #2811 paging as _find_ttl_expired — the Python
        # _gpu_rental_window_open filter must not starve the tail.
        out: list[Job] = []
        offset = 0
        while True:
            page = list(session.execute(stmt.order_by(Job.id).offset(offset).limit(self.batch_size)).scalars().all())
            out.extend(page)
            if len(page) < self.batch_size:
                return out
            offset += self.batch_size

    def _expire(self, session: Any, job: Job, reason: str) -> bool:
        """Apply the same transition JobService._ensure_not_expired already uses.

        The conditional UPDATE is the compare-and-swap: a concurrent
        completion/cancel that committed first makes rowcount 0 so this sweep
        does not clobber a terminal state (#1805).
        """
        result = session.execute(
            update(Job)
            .where(col(Job.id) == job.id, col(Job.state).in_(_ACTIVE_STATES))
            .values(state="EXPIRED", error=reason)
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) != 1:
            session.expunge(job)
            return False
        session.refresh(job)
        # #4910: close a never-escrowed pending payment in the same
        # transaction — an expired job must not read "pending" forever.
        _close_unfunded_payment_on_expiry(session, job)
        return True

    def _sweep_ttl_expired(self, session: Any, counts: dict[str, int], seen: set[str]) -> None:
        now = datetime.now(UTC)
        for job in self._find_ttl_expired(session):
            if _gpu_rental_window_open(job, now):
                # #2317: expires_at passed but the purchased rental window is
                # still open — leave it RUNNING for the reconcile/submit path.
                continue
            seen.add(job.id)
            try:
                if self.dry_run:
                    counts["ttl_expired"] += 1
                    logger.info(
                        "[DRY-RUN] Would expire abandoned job %s (TTL elapsed at %s)",
                        job.id,
                        job.expires_at,
                    )
                elif self._expire(session, job, "job expired"):
                    counts["ttl_expired"] += 1
                    logger.info("Expired abandoned job %s (TTL elapsed at %s)", job.id, job.expires_at)
                else:
                    logger.info("Job %s left active states before expiry sweep; skipping", job.id)
            except _OPS_ERRORS as e:
                counts["failed"] += 1
                logger.error("Failed to expire job %s: %s", job.id, e)

    def _sweep_miner_dead(self, session: Any, counts: dict[str, int], seen: set[str]) -> None:
        now = datetime.now(UTC)
        for job in self._find_miner_dead(session):
            if job.id in seen:
                continue
            if _gpu_rental_window_open(job, now):
                # #2317: same protection as the TTL sweep — a live rental is
                # not abandoned just because its miner heartbeat went stale.
                continue
            try:
                if self.dry_run:
                    counts["miner_dead"] += 1
                    logger.info(
                        "[DRY-RUN] Would expire job %s: miner %s offline past %ss grace period",
                        job.id,
                        job.assigned_miner_id,
                        self.miner_dead_seconds,
                    )
                elif self._expire(session, job, "job abandoned: assigned miner offline"):
                    counts["miner_dead"] += 1
                    logger.info(
                        "Expired job %s: miner %s offline past %ss grace period",
                        job.id,
                        job.assigned_miner_id,
                        self.miner_dead_seconds,
                    )
                else:
                    logger.info("Job %s left RUNNING before miner-dead expiry; skipping", job.id)
            except _OPS_ERRORS as e:
                counts["failed"] += 1
                logger.error("Failed to expire job %s: %s", job.id, e)

    def run_once(self) -> dict[str, int]:
        """One sweep. Returns counts for logging and tests."""
        counts = {"ttl_expired": 0, "miner_dead": 0, "failed": 0}
        with self._session_factory() as session:
            seen: set[str] = set()
            self._sweep_ttl_expired(session, counts, seen)
            self._sweep_miner_dead(session, counts, seen)

            if not self.dry_run:
                try:
                    session.commit()
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Stale job reaper commit failed: %s", e)
                    session.rollback()
            else:
                session.rollback()
        logger.debug(
            "Stale job reaper complete: dry_run=%s ttl_expired=%s miner_dead=%s failed=%s",
            self.dry_run,
            counts["ttl_expired"],
            counts["miner_dead"],
            counts["failed"],
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Stale job reaper started: interval=%ss miner_dead_grace=%ss batch=%s dry_run=%s",
            self.interval_seconds,
            self.miner_dead_seconds,
            self.batch_size,
            self.dry_run,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                (await run_in_threadpool(self.run_once))
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Stale job reaper sweep failed: %s", e)
