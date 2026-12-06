from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel

# #3133 MKT-PROVTYPE-1: what kind of provider a miner row represents.
# ``compute_gpu`` sells raw compute, ``software_service`` sells catalogue
# services (whisper/ffmpeg-class), ``hybrid`` does both. The marketplace
# restructure keys its structured offer fields off this distinction.
PROVIDER_KIND_COMPUTE_GPU = "compute_gpu"
PROVIDER_KIND_SOFTWARE_SERVICE = "software_service"
PROVIDER_KIND_HYBRID = "hybrid"
PROVIDER_KINDS: frozenset[str] = frozenset({PROVIDER_KIND_COMPUTE_GPU, PROVIDER_KIND_SOFTWARE_SERVICE, PROVIDER_KIND_HYBRID})

# Capability keys that mark a miner as selling raw GPU compute.
_GPU_CAPABILITY_KEYS = frozenset({"gpu", "gpu_memory", "gpu_memory_gb", "vram", "vram_gb", "cuda_version", "gpu_count"})
# Capability keys that mark a miner as selling software/catalogue services.
_SERVICE_CAPABILITY_KEYS = frozenset(
    {"service_type", "service_types", "services", "software", "software_services", "catalog_service"}
)


def derive_provider_kind(capabilities: dict[str, Any] | None) -> str:
    """Infer ``provider_kind`` from a miner's free-form capabilities (#3133).

    Explicit is better than inferred — callers should pass ``provider_kind``
    (schema field or ``capabilities["provider_kind"]``) when known; this is
    the fallback for registrations and the migration backfill. GPU markers
    and service markers are checked independently so a provider selling both
    lands on ``hybrid``; a miner with neither keeps the fleet's historical
    ``compute_gpu`` default.
    """
    caps = capabilities or {}
    has_gpu = any(caps.get(key) for key in _GPU_CAPABILITY_KEYS)
    has_service = any(caps.get(key) for key in _SERVICE_CAPABILITY_KEYS)
    if has_gpu and has_service:
        return PROVIDER_KIND_HYBRID
    if has_service:
        return PROVIDER_KIND_SOFTWARE_SERVICE
    return PROVIDER_KIND_COMPUTE_GPU


def resolve_provider_kind(
    explicit: str | None,
    capabilities: dict[str, Any] | None,
) -> str:
    """Explicit kind (validated) > ``capabilities['provider_kind']`` > derived."""
    caps = capabilities or {}
    declared = explicit or caps.get("provider_kind")
    if isinstance(declared, str) and declared in PROVIDER_KINDS:
        return declared
    return derive_provider_kind(caps)


class Miner(SQLModel, table=True):
    __tablename__ = "miner"
    __table_args__ = {"extend_existing": True}

    id: str = Field(primary_key=True, index=True)
    region: str | None = Field(default=None, index=True)
    provider_kind: str = Field(default=PROVIDER_KIND_COMPUTE_GPU, index=True)
    capabilities: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    concurrency: int = Field(default=1)
    status: str = Field(default="ONLINE", index=True)
    inflight: int = Field(default=0)
    extra_metadata: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    last_heartbeat: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)
    session_token: str | None = None
    last_job_at: datetime | None = Field(default=None, index=True)
    jobs_completed: int = Field(default=0)
    jobs_failed: int = Field(default=0)
    total_job_duration_ms: int = Field(default=0)
    average_job_duration_ms: float = Field(default=0.0)
    last_receipt_id: str | None = Field(default=None, index=True)


# MINER-CAPACITY-SELFREPORT-1 (#4301): MinerRegister.concurrency is a
# self-report with no verification binding — a miner can advertise slots it
# does not have and pull jobs it cannot run. Until the miner has job-success
# telemetry (completed jobs), the schedulable cap ramps with verified
# completions instead of trusting the declaration outright.
_UNPROVEN_MINER_CONCURRENCY_FLOOR = 2


def effective_concurrency(miner: Miner) -> int:
    """Schedulable slot cap for ``miner`` — declared concurrency ramped by
    verifiable completions (#4301).

    ``min(declared, max(floor, jobs_completed))``: an unproven miner gets at
    most the floor regardless of its claim; each completed job raises the
    cap by one until the declared value binds.
    """
    declared = miner.concurrency or 1
    proven = miner.jobs_completed or 0
    return min(declared, max(_UNPROVEN_MINER_CONCURRENCY_FLOOR, proven))


__all__ = [
    "PROVIDER_KINDS",
    "PROVIDER_KIND_COMPUTE_GPU",
    "PROVIDER_KIND_HYBRID",
    "PROVIDER_KIND_SOFTWARE_SERVICE",
    "Miner",
    "derive_provider_kind",
    "effective_concurrency",
    "resolve_provider_kind",
]
