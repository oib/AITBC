"""Per-miner availability samples for reputation uptime (#3135 REP-UPTIME-1).

``MinerUptimeSampler`` appends one row per miner per sample bucket; the
``(miner_id, sampled_at)`` uniqueness makes a re-run inside the same bucket
idempotent. ``reputation_derivation._uptime`` reads the trailing window to
score measured uptime instead of relying only on the point-in-time
``Miner.status``/``last_heartbeat`` snapshot.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


class MinerUptimeSample(SQLModel, table=True):
    """One bucketed availability observation for a miner.

    ``sampled_at`` is floored to the sampler interval
    (``COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS``, default 60 s) so every
    miner has at most one row per bucket — that is what the unique
    constraint enforces. ``online`` records whether the miner met the
    dispatch "online" bar (``status == ONLINE`` and heartbeat fresher than
    ``COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS``) at sample time.
    """

    __tablename__ = "miner_uptime_sample"
    __table_args__ = (
        # One sample per miner per bucket: the sampler floors ``now`` to the
        # interval boundary, so a re-run inside the same bucket updates the
        # row instead of double-counting the interval.
        UniqueConstraint("miner_id", "sampled_at", name="uq_miner_uptime_sample_miner_bucket"),
        {"extend_existing": True},
    )

    id: int | None = Field(default=None, primary_key=True)
    miner_id: str = Field(index=True, foreign_key="miner.id")
    sampled_at: datetime = Field(index=True)
    online: bool = Field(default=False)


__all__ = ["MinerUptimeSample"]
