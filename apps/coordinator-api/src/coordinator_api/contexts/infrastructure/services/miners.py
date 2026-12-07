from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

_MINER_HEARTBEAT_CUTOFF_SECONDS = int(os.getenv("COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS", "300"))

# R12-07: MinerRegister.concurrency is client-supplied; clamp server-side too
# so a direct service caller cannot register an unbounded slot count.
_MAX_MINER_CONCURRENCY = 64
from typing import Any
from uuid import uuid4

from sqlalchemy import case, func, update
from sqlmodel import Session, col, select

from ..domain import Job, Miner, effective_concurrency, resolve_provider_kind
from ...payments.provider_binding import WALLET_CAPABILITY_KEY
from ....custom_types import JobState
from ....schemas import AssignedJob, MinerHeartbeat, MinerRegister
from .jobs import JobService


class MinerService:
    def __init__(self, session: Session):
        self.session = session

    def register(self, miner_id: str, payload: MinerRegister) -> Miner:
        miner = self.session.get(Miner, miner_id)
        session_token = uuid4().hex
        # G2: the payout address is folded into capabilities rather than kept in
        # extra_metadata, because heartbeat() replaces extra_metadata wholesale and
        # would drop it on the next beat. A miner that puts wallet_address straight
        # into its capabilities dict works without the explicit field.
        capabilities = dict(payload.capabilities or {})
        if payload.wallet_address:
            capabilities[WALLET_CAPABILITY_KEY] = payload.wallet_address
        concurrency = max(1, min(payload.concurrency, _MAX_MINER_CONCURRENCY))
        # #3133 MKT-PROVTYPE-1: explicit provider_kind wins, then
        # capabilities["provider_kind"], then capability-marker inference.
        provider_kind = resolve_provider_kind(payload.provider_kind, capabilities)
        if miner is None:
            miner = Miner(
                id=miner_id,
                capabilities=capabilities,
                concurrency=concurrency,
                region=payload.region,
                provider_kind=provider_kind,
                session_token=session_token,
            )
            self.session.add(miner)
        else:
            miner.capabilities = capabilities
            miner.concurrency = concurrency
            miner.region = payload.region
            miner.provider_kind = provider_kind
            miner.session_token = session_token
        miner.inflight = 0
        miner.last_heartbeat = datetime.now(UTC)
        miner.status = "ONLINE"
        self.session.commit()
        self.session.refresh(miner)
        return miner

    def heartbeat(self, miner_id: str, payload: MinerHeartbeat | dict[str, Any]) -> Miner:
        if not isinstance(payload, MinerHeartbeat):
            payload = MinerHeartbeat.model_validate(payload)
        miner = self.session.get(Miner, miner_id)
        if miner is None:
            raise KeyError("miner not registered")
        miner.status = payload.status
        # #4301: inflight is server truth, not a client self-report — recount
        # the miner's RUNNING jobs. A heartbeat claiming inflight=0 while
        # holding assignments previously bypassed the concurrency gate; the
        # recount also heals slots leaked by jobs that expired without
        # reaching release().
        miner.inflight = self._running_job_count(miner_id)
        metadata = dict(payload.metadata)
        if payload.architecture is not None:
            metadata["architecture"] = payload.architecture
        if payload.edge_optimized is not None:
            metadata["edge_optimized"] = payload.edge_optimized
        if payload.network_latency_ms is not None:
            metadata["network_latency_ms"] = payload.network_latency_ms
        miner.extra_metadata = metadata
        miner.last_heartbeat = datetime.now(UTC)
        self.session.add(miner)
        self.session.commit()
        self.session.refresh(miner)
        return miner

    def poll(self, miner_id: str, max_wait_seconds: int) -> AssignedJob | None:
        miner = self.session.get(Miner, miner_id)
        if miner is None:
            raise KeyError("miner not registered")

        # #4375: reserve the capacity slot atomically BEFORE claiming a
        # job. The old read-check-write let N concurrent polls all pass
        # the inflight gate on the same stale read — the per-job claim
        # CAS serializes the job row, not the miner's slot — and each
        # then wrote ``inflight += 1`` from that stale value (lost
        # update: over-assignment AND an under-counted counter). The
        # conditional UPDATE is the compare-and-swap on the slot
        # itself; rowcount 0 means another poll took the last slot.
        cap = effective_concurrency(miner)
        reserved = self.session.execute(
            update(Miner)
            .where(col(Miner.id) == miner_id, col(Miner.inflight) < cap)
            .values(inflight=Miner.inflight + 1)
            .execution_options(synchronize_session=False)
        )
        if getattr(reserved, "rowcount", 0) != 1:
            return None
        self.session.commit()
        self.session.refresh(miner)

        job_service = JobService(self.session)
        job = job_service.acquire_next_job(miner)
        if not job:
            self._release_poll_slot(miner_id)
            return None

        miner.last_heartbeat = datetime.now(UTC)
        miner.last_job_at = datetime.now(UTC)
        self.session.add(miner)
        self.session.commit()
        return job_service.to_assigned(job)

    def _release_poll_slot(self, miner_id: str) -> None:
        """#4375: return a reserved-but-unused poll slot.

        Only called on a clean "no job available" — a claim exception
        leaves the slot counted, which is the fail-safe direction (the
        #4301 heartbeat recount heals it) rather than freeing a slot a
        # just-claimed RUNNING job still occupies.
        """
        self.session.execute(
            update(Miner)
            .where(col(Miner.id) == miner_id)
            .values(inflight=case((col(Miner.inflight) > 0, col(Miner.inflight) - 1), else_=0))
            .execution_options(synchronize_session=False)
        )
        self.session.commit()

    def release(
        self,
        miner_id: str,
        success: bool | None = None,
        duration_ms: int | None = None,
        receipt_id: str | None = None,
    ) -> None:
        miner = self.session.get(Miner, miner_id)
        if miner is None:
            return
        # #4375: the decrement must be the same atomic UPDATE as the poll
        # reservation — an ORM read-modify-write here reads a stale
        # snapshot when it races a poll's +1 or another release, and the
        # absolute write-back clobbers the concurrent update (lost
        # update → phantom free slot → over-assignment). The cosmetic
        # stats below stay ORM.
        self.session.execute(
            update(Miner)
            .where(col(Miner.id) == miner_id)
            .values(inflight=case((col(Miner.inflight) > 0, col(Miner.inflight) - 1), else_=0))
            .execution_options(synchronize_session=False)
        )
        if success is True:
            miner.jobs_completed += 1
            if duration_ms is not None:
                miner.total_job_duration_ms += duration_ms
                miner.average_job_duration_ms = miner.total_job_duration_ms / max(miner.jobs_completed, 1)
        elif success is False:
            miner.jobs_failed += 1
        if receipt_id:
            miner.last_receipt_id = receipt_id
        self.session.add(miner)
        self.session.commit()

    def _running_job_count(self, miner_id: str) -> int:
        """Count the miner's RUNNING jobs — the server-side slot occupancy."""
        stmt = (
            select(func.count()).select_from(Job).where(Job.assigned_miner_id == miner_id, Job.state == JobState.running.value)
        )
        return int(self.session.execute(stmt).scalar_one())

    def get(self, miner_id: str) -> Miner:
        miner = self.session.get(Miner, miner_id)
        if miner is None:
            raise KeyError("miner not registered")
        return miner

    def list_records(self) -> list[Miner]:
        return list(self.session.scalars(select(Miner)).all())

    def online_count(self) -> int:
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=_MINER_HEARTBEAT_CUTOFF_SECONDS)
        statement = select(Miner).where(Miner.status == "ONLINE", Miner.last_heartbeat >= cutoff)
        result = self.session.execute(statement)
        return len(result.all())

    def deregister(self, miner_id: str) -> None:
        """Deregister a miner from the system"""
        miner = self.session.get(Miner, miner_id)
        if miner is None:
            raise KeyError("miner not registered")

        # Set status to OFFLINE instead of deleting to maintain history
        miner.status = "OFFLINE"
        miner.session_token = None
        self.session.add(miner)
        self.session.commit()
