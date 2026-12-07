from __future__ import annotations

import datetime as dt
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> dt.datetime:
    """Current UTC time, as a column default.

    Passed to `default=`/`onupdate=` as a callable so SQLAlchemy evaluates it per row.
    Passing `dt.datetime.now(dt.UTC)` directly binds one import-time value to every row.
    """
    return dt.datetime.now(dt.UTC)


class ServiceType(StrEnum):
    """Supported service types"""

    WHISPER = "whisper"
    STABLE_DIFFUSION = "stable_diffusion"
    LLM_INFERENCE = "llm_inference"
    FFMPEG = "ffmpeg"
    BLENDER = "blender"


class Base(DeclarativeBase):
    pass


class Miner(Base):
    __tablename__ = "miners"

    miner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    api_key_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    addr: Mapped[str] = mapped_column(String(256))
    proto: Mapped[str] = mapped_column(String(32))
    gpu_vram_gb: Mapped[float] = mapped_column(Float)
    gpu_name: Mapped[str | None] = mapped_column(String(128))
    cpu_cores: Mapped[int] = mapped_column(Integer)
    ram_gb: Mapped[float] = mapped_column(Float)
    max_parallel: Mapped[int] = mapped_column(Integer)
    base_price: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    tags: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list)
    trust_score: Mapped[float] = mapped_column(Float, default=0.5)
    region: Mapped[str | None] = mapped_column(String(64))
    # v0.6.7: chain awareness + wallet for reward payments
    chain_id: Mapped[str] = mapped_column(String(64), default="ait-hub", index=True)
    wallet_address: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # #3227: api_key_hash is the bearer credential itself — two miners sharing
    # a key made get_miner_from_token resolve whichever row the DB returned
    # first. The constraint makes the credential single-owner; existing DBs
    # get it from the alembic revision (which refuses to run over duplicate
    # hashes rather than silently picking a survivor).
    __table_args__ = (UniqueConstraint("api_key_hash", name="uq_miners_api_key_hash"),)

    status: Mapped[MinerStatus] = relationship(back_populates="miner", cascade="all, delete-orphan", uselist=False)
    feedback: Mapped[list[Feedback]] = relationship(back_populates="miner", cascade="all, delete-orphan")
    # #3214: these three children previously reached Miner only through a
    # plain ``backref`` — default cascade "save-update, merge" made the ORM
    # NULL the (non-nullable) child FKs on parent delete instead of letting
    # the DB's ON DELETE CASCADE fire, so DELETE /v1/miners/{id} died with
    # IntegrityError for every miner carrying service_configs / sla_metrics /
    # sla_violations rows. ``all, delete-orphan`` makes the ORM delete the
    # children explicitly — deterministic on Postgres and on FK-unenforced
    # SQLite — matching the DB-level ondelete="CASCADE" declared on each FK.
    service_configs: Mapped[list[ServiceConfig]] = relationship(back_populates="miner", cascade="all, delete-orphan")
    sla_metrics: Mapped[list[SLAMetric]] = relationship(back_populates="miner", cascade="all, delete-orphan")
    sla_violations: Mapped[list[SLAViolation]] = relationship(back_populates="miner", cascade="all, delete-orphan")


class MinerStatus(Base):
    __tablename__ = "miner_status"

    miner_id: Mapped[str] = mapped_column(ForeignKey("miners.miner_id", ondelete="CASCADE"), primary_key=True)
    queue_len: Mapped[int] = mapped_column(Integer, default=0)
    busy: Mapped[bool] = mapped_column(Boolean, default=False)
    avg_latency_ms: Mapped[int | None] = mapped_column(Integer)
    temp_c: Mapped[int | None] = mapped_column(Integer)
    mem_free_gb: Mapped[float | None] = mapped_column(Float)
    uptime_pct: Mapped[float | None] = mapped_column(Float)  # SLA metric
    last_heartbeat_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    miner: Mapped[Miner] = relationship(back_populates="status")


class MatchRequest(Base):
    __tablename__ = "match_requests"
    # One match request per job_id (#1553): duplicate POST /v1/match calls
    # used to append duplicate MatchRequest/MatchResult rows that feed
    # billing sums. create_all builds fresh DBs with the constraint; existing
    # DBs get it from the alembic revision (dedup first).
    __table_args__ = (UniqueConstraint("job_id", name="uq_match_request_job_id"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False)
    requirements: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    hints: Mapped[dict[str, object]] = mapped_column(JSON, default=dict)
    top_k: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    results: Mapped[list[MatchResult]] = relationship(back_populates="request", cascade="all, delete-orphan")


class MatchResult(Base):
    __tablename__ = "match_results"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    request_id: Mapped[UUID] = mapped_column(ForeignKey("match_requests.id", ondelete="CASCADE"), index=True)
    miner_id: Mapped[str] = mapped_column(String(64), index=True)
    score: Mapped[float] = mapped_column(Float)
    explain: Mapped[str | None] = mapped_column(Text)
    eta_ms: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))

    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)

    request: Mapped[MatchRequest] = relationship(back_populates="results")


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False)
    miner_id: Mapped[str] = mapped_column(ForeignKey("miners.miner_id", ondelete="CASCADE"), nullable=False, index=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    fail_code: Mapped[str | None] = mapped_column(String(64))
    tokens_spent: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)

    miner: Mapped[Miner] = relationship(back_populates="feedback")


class ServiceConfig(Base):
    """Service configuration for a miner"""

    __tablename__ = "service_configs"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    miner_id: Mapped[str] = mapped_column(ForeignKey("miners.miner_id", ondelete="CASCADE"), nullable=False)
    service_type: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    pricing: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list)
    max_concurrent: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    # One config row per miner per service type (#1397): the create route's
    # select-then-insert raced into duplicate rows, after which every
    # scalar_one_or_none lookup for that pair raised MultipleResultsFound.
    __table_args__ = (UniqueConstraint("miner_id", "service_type", name="uq_service_config_miner_type"),)

    miner: Mapped[Miner] = relationship(back_populates="service_configs")


class SLAMetric(Base):
    """SLA metrics tracking for miners"""

    __tablename__ = "sla_metrics"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    miner_id: Mapped[str] = mapped_column(ForeignKey("miners.miner_id", ondelete="CASCADE"), nullable=False, index=True)
    metric_type: Mapped[str] = mapped_column(String(32), nullable=False)  # uptime, response_time, completion_rate, capacity
    metric_value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    is_violation: Mapped[bool] = mapped_column(Boolean, default=False)
    timestamp: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    meta_data: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)

    miner: Mapped[Miner] = relationship(back_populates="sla_metrics")


class SLAViolation(Base):
    """SLA violation tracking"""

    __tablename__ = "sla_violations"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    miner_id: Mapped[str] = mapped_column(ForeignKey("miners.miner_id", ondelete="CASCADE"), nullable=False, index=True)
    violation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)  # critical, high, medium, low
    metric_value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    violation_duration_ms: Mapped[int | None] = mapped_column(Integer)
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    meta_data: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)

    miner: Mapped[Miner] = relationship(back_populates="sla_violations")


class CapacitySnapshot(Base):
    """Capacity planning snapshots"""

    __tablename__ = "capacity_snapshots"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    total_miners: Mapped[int] = mapped_column(Integer, nullable=False)
    active_miners: Mapped[int] = mapped_column(Integer, nullable=False)
    total_parallel_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    total_queue_length: Mapped[int] = mapped_column(Integer, nullable=False)
    capacity_utilization_pct: Mapped[float] = mapped_column(Float, nullable=False)
    forecast_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    recommended_scaling: Mapped[str] = mapped_column(String(32), nullable=False)
    scaling_reason: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    meta_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class RewardPayout(Base):
    """Reward payout record (v0.6.7).

    Tracks reward payouts per miner per epoch to prevent duplicate payouts
    and provide an audit trail of all reward distributions.

    The unique constraint is the duplicate-payout guarantee, not documentation: it is
    enforced by the database, so it survives restarts, holds across replicas, and
    serializes concurrent distribution runs. In-process bookkeeping does none of that.
    """

    __tablename__ = "reward_payouts"
    __table_args__ = (UniqueConstraint("miner_id", "chain_id", "epoch_number", name="uq_reward_payout_miner_chain_epoch"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    miner_id: Mapped[str] = mapped_column(String(64), index=True)
    chain_id: Mapped[str] = mapped_column(String(64), index=True)
    epoch_number: Mapped[int] = mapped_column(Integer, index=True)
    amount: Mapped[int] = mapped_column(Integer)  # in compute-units
    tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # #3058 respin: the wallet this payout attempt paid, persisted BEFORE
    # the chain submit (with the deterministic tx_hash). Reconciliation
    # matches sealed txs against THIS address, not the miner's current
    # wallet — a post-submit wallet rotation must not turn a landed
    # payout into a "proven absent" resubmit (double payment).
    recipient: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # pending, paid, failed, retry (payable-again, attempts remain),
    # exhausted (attempt cap spent — terminal, operator-only),
    # voided (registration deleted — never payable again, #3221).
    status: Mapped[str] = mapped_column(String(32), default="pending")
    # #3221: set when the miner_id is deregistered. Payout rows are keyed by
    # the bare miner_id, so without this a re-registered id would inherit
    # the deleted registration's retry/resubmit obligations and pay them to
    # the NEW wallet. The reconcile sweep and claim-resurrection paths
    # filter on this flag; 'paid' rows keep it set as audit that the
    # registration ended.
    voided: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # #3058: bounded reconciliation retries. 'retry' marks a payout whose
    # chain lookup proved the reward tx never landed; each reconcile pass
    # or claim-reclaim that resubmits it increments this — reclaim consumes
    # the same budget, so the cap cannot be bypassed via distribute_rewards.
    # At the cap the row becomes 'exhausted' for operator attention instead
    # of looping forever.
    reconcile_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    paid_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # #3220: stamped immediately before EVERY chain submit (first attempt and
    # each resubmit, via _pay_claim). The reconcile in-flight guard measures
    # age from THIS, not created_at — a resubmitted payout must wait out the
    # min-age window again instead of being re-examined on the next cycle.
    # NULL on rows that have never reached a submit; the sweep falls back to
    # created_at for those.
    last_submitted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # #4431: the signer nonce this payout's last submit used, stamped in the
    # same pre-submit commit as tx_hash/recipient/last_submitted_at. The
    # reconcile resubmit reuses it so the retry is the SAME nonce slot —
    # same-signer+nonce admits at most one sealed tx, so even a wrong
    # "provably absent" verdict can never pay twice.
    submit_nonce: Mapped[int | None] = mapped_column(Integer, nullable=True)


class RewardShare(Base):
    """Persistent, evidence-backed miner share for one reward epoch (#3058).

    This is the ONLY share source the payout path reads. Shares are
    accumulated per (miner, chain, epoch, source) and a row only counts
    toward payouts when ``verified`` is true — which is set exclusively by
    ``record_verified_share`` requiring an ``evidence_tx_hash`` pointing at
    sealed chain data proving the work (e.g. the job's escrow-release or
    receipt tx). Caller-asserted scores/shares from ``record_contribution``
    never reach this table, so self-reported contribution cannot move money.
    """

    __tablename__ = "reward_shares"
    __table_args__ = (
        UniqueConstraint("miner_id", "chain_id", "epoch_number", "source", name="uq_reward_share_miner_chain_epoch_source"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    miner_id: Mapped[str] = mapped_column(String(64), index=True)
    chain_id: Mapped[str] = mapped_column(String(64), index=True)
    epoch_number: Mapped[int] = mapped_column(Integer, index=True)
    shares: Mapped[int] = mapped_column(Integer, default=0)
    jobs_completed: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(64), default="verified_chain")
    evidence_tx_hash: Mapped[str] = mapped_column(String(128))
    verified: Mapped[bool] = mapped_column(Boolean, default=True)
    # #3221: set when the miner_id is deregistered — unpaid shares belong
    # to the registration that earned them; a re-registered id must not
    # collect them. The payout share query filters on this flag.
    voided: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class RewardShareEvidence(Base):
    """Idempotency + audit record for verified-share evidence (#3216).

    ``record_verified_share`` inserts one row per ``evidence_tx_hash`` inside
    the same transaction as the ``reward_shares`` accumulation. The unique
    constraint is the replay guard: before this table existed every call added
    shares unconditionally and overwrote ``reward_shares.evidence_tx_hash``, so
    a retried or replayed feed call double-counted a miner's payable shares
    (AUDIT-POOLHUB-VERIFIED-SHARE-RETRY-DOUBLE-COUNTS-NO-EVIDENCE-IDEMPOTENCY-1).

    The stored payload (miner/chain/epoch/source/shares/jobs_completed) lets
    the writer tell an identical retry — a no-op — apart from a conflicting
    attestation reusing the same hash, which is rejected. The hash is keyed
    globally: one sealed transaction attests one share payload. A feed that
    legitimately needs one tx to cover several miners must derive a distinct
    evidence reference per miner (e.g. per-job receipt txs) — fail-closed.
    """

    __tablename__ = "reward_share_evidence"
    __table_args__ = (UniqueConstraint("evidence_tx_hash", name="uq_reward_share_evidence_tx_hash"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    evidence_tx_hash: Mapped[str] = mapped_column(String(128))
    miner_id: Mapped[str] = mapped_column(String(64))
    chain_id: Mapped[str] = mapped_column(String(64))
    epoch_number: Mapped[int] = mapped_column(Integer)
    shares: Mapped[int] = mapped_column(Integer)
    jobs_completed: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
