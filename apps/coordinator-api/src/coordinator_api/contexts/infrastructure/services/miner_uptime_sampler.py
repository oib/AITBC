"""Periodically sample per-miner availability for reputation uptime (#3135 REP-UPTIME-1).

The reputation derivation's ``uptime`` subscore was a point-in-time
approximation (``Miner.status`` + ``last_heartbeat`` freshness). This sampler
records what the dispatch "online" bar actually observed, once per miner per
sample bucket, into ``miner_uptime_sample``; the derivation then prefers the
measured online fraction over the trailing window once a miner has enough
samples. Samples older than the retention window are pruned on the same pass.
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

from aitbc.aitbc_logging import get_logger
from ....storage.db import get_engine
from ..domain import Miner, MinerUptimeSample
from .jobs import _MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)

# Expected failure surface for the sampler sweeps: filesystem/JSON,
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


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def sampler_enabled() -> bool:
    """The sampler is on by default — reputation uptime is dead data without it."""
    return os.getenv("COORDINATOR_UPTIME_SAMPLER_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


class MinerUptimeSampler:
    """Record one availability sample per miner per sample bucket."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        retention_days: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        # Clamp the interval to >= 1 s: a zero/negative value would make
        # _bucket_start raise ZeroDivisionError (outside _OPS_ERRORS) and kill
        # the sweeper task, and asyncio.sleep would busy-loop on it.
        # `is not None` (not `or`) so an explicit 0 reaches the clamp —
        # retention_days=0 means "keep forever", not "fall back to env".
        self.interval_seconds = max(
            1,
            interval_seconds if interval_seconds is not None else _env_int("COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS", 60),
        )
        self.retention_days = max(
            0,
            retention_days if retention_days is not None else _env_int("COORDINATOR_UPTIME_SAMPLE_RETENTION_DAYS", 30),
        )
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _to_naive_utc(self, dt: datetime) -> datetime:
        """Stored heartbeats may be naive UTC or aware; normalise for comparison."""
        if dt.tzinfo is None:
            return dt
        return dt.astimezone(UTC).replace(tzinfo=None)

    def _bucket_start(self, now: datetime) -> datetime:
        """Floor ``now`` (naive UTC) to the sample-interval boundary.

        ``now`` is naive UTC, so ``timestamp()`` needs the tz re-attached —
        a bare call would read it as local time and shift the bucket on
        non-UTC hosts.
        """
        epoch = int(now.replace(tzinfo=UTC).timestamp())
        bucket_epoch = epoch - (epoch % self.interval_seconds)
        return datetime.fromtimestamp(bucket_epoch, tz=UTC).replace(tzinfo=None)

    def _miner_online(self, miner: Miner, now: datetime) -> bool:
        """The dispatch/reaper "online" bar: ONLINE status + fresh heartbeat."""
        if (miner.status or "") != "ONLINE":
            return False
        heartbeat = self._to_naive_utc(miner.last_heartbeat)
        return (now - heartbeat).total_seconds() <= _MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS

    def _samples_for_bucket(self, session: Any, bucket: datetime) -> dict[str, MinerUptimeSample]:
        """Existing samples stamped with this bucket, keyed by miner id."""
        stmt = select(MinerUptimeSample).where(col(MinerUptimeSample.sampled_at) == bucket)
        return {s.miner_id: s for s in session.scalars(stmt).all()}

    def _prune(self, session: Any, now: datetime) -> int:
        """Delete samples older than the retention window; returns rows removed."""
        cutoff = now - timedelta(days=self.retention_days)
        result = session.execute(delete(MinerUptimeSample).where(col(MinerUptimeSample.sampled_at) < cutoff))
        return int(getattr(result, "rowcount", 0) or 0)

    def run_once(self) -> dict[str, int]:
        """One sampling pass plus the retention prune. Returns counts for logging and tests."""
        counts = {"miners": 0, "online": 0, "offline": 0, "written": 0, "pruned": 0, "failed": 0}
        now = datetime.now(UTC).replace(tzinfo=None)
        bucket = self._bucket_start(now)
        with self._session_factory() as session:
            miners = list(session.scalars(select(Miner)).all())
            counts["miners"] = len(miners)
            existing = self._samples_for_bucket(session, bucket)
            for miner in miners:
                try:
                    online = self._miner_online(miner, now)
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Uptime sampler could not evaluate miner %s: %s", miner.id, e)
                    continue
                counts["online" if online else "offline"] += 1
                sample = existing.get(miner.id)
                if sample is None:
                    session.add(MinerUptimeSample(miner_id=miner.id, sampled_at=bucket, online=online))
                else:
                    sample.online = online
                counts["written"] += 1
            if self.retention_days > 0:
                try:
                    counts["pruned"] = self._prune(session, now)
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Uptime sampler retention prune failed: %s", e)
            try:
                session.commit()
            except _OPS_ERRORS as e:
                counts["failed"] += 1
                logger.error("Miner uptime sampler commit failed: %s", e)
                session.rollback()
        logger.debug(
            "Miner uptime sampler complete: miners=%s online=%s offline=%s written=%s pruned=%s failed=%s",
            counts["miners"],
            counts["online"],
            counts["offline"],
            counts["written"],
            counts["pruned"],
            counts["failed"],
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Miner uptime sampler started: interval=%ss retention_days=%s",
            self.interval_seconds,
            self.retention_days,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                (await run_in_threadpool(self.run_once))
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Miner uptime sampler sweep failed: %s", e)
