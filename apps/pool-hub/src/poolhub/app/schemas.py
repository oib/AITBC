from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# MEM-POOLHUB-MATCH-BOUNDS-1 (#3897): anonymous POST /v1/match used to accept
# requirements/hints of arbitrary size — stored verbatim in the JSONB columns
# (8-day retention via the SLA sweep) and json.dumps'd whole into the
# match-requests Redis list. Each embedded document is capped at ~64KiB
# serialized; job_id is capped at the String(64) column width so an over-long
# id answers 422 instead of 500ing on a DataError at flush time.
_MAX_EMBEDDED_JSON_BYTES = 64 * 1024


class MatchRequestPayload(BaseModel):
    job_id: str = Field(max_length=64)
    requirements: dict[str, Any] = Field(default_factory=dict)
    hints: dict[str, Any] = Field(default_factory=dict)
    top_k: int = Field(default=1, ge=1, le=50)
    redis_error: str | None = None

    @field_validator("requirements", "hints")
    @classmethod
    def _cap_serialized_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value).encode()) > _MAX_EMBEDDED_JSON_BYTES:
            raise ValueError(f"serialized size exceeds {_MAX_EMBEDDED_JSON_BYTES} bytes")
        return value


class MatchCandidate(BaseModel):
    """A miner offered for a job.

    ``price`` is ``Decimal``, not ``float``: it is read from ``Miner.base_price``
    (``Numeric(20, 8)``) in ``routers/match.py`` and written back to ``MatchResult.price``
    (``Numeric(20, 8)``) in ``repositories/match_repository.py``. Declaring it ``float``
    put a binary floating-point round trip in the middle of that path, losing precision at
    the eighth decimal for no reason. ``score`` stays ``float`` — it is a ranking weight,
    not money.
    """

    miner_id: str
    addr: str
    proto: str
    score: float
    explain: str | None = None
    eta_ms: int | None = None
    price: Decimal | None = None


class MatchResponse(BaseModel):
    job_id: str
    candidates: list[MatchCandidate]


class HealthResponse(BaseModel):
    status: str
    db: bool
    redis: bool
    # None when the count could not be read (V23-96).  Reporting 0 there would be
    # indistinguishable from "no miners are online", which is a different answer.
    miners_online: int | None = None
    db_error: str | None = None
    redis_error: str | None = None
    miners_error: str | None = None
    # #4419: first-time POST /v1/miners/register 503s when
    # POOLHUB_MINER_REGISTRATION_KEY is unset — surface that on /health so a
    # node that cannot admit new miners does not look healthy. Never carries
    # the key value itself.
    miner_registration: str | None = None


class MetricsResponse(BaseModel):
    detail: str = "Prometheus metrics output"


# Service Configuration Schemas
class ServiceConfigBase(BaseModel):
    """Base service configuration"""

    enabled: bool = Field(False, description="Whether service is enabled")
    config: dict[str, Any] = Field(default_factory=dict, description="Service-specific configuration")
    pricing: dict[str, Any] = Field(default_factory=dict, description="Pricing configuration")
    capabilities: list[str] = Field(default_factory=list, description="Service capabilities")
    max_concurrent: int = Field(1, ge=1, le=10, description="Maximum concurrent jobs")


class ServiceConfigCreate(ServiceConfigBase):
    """Service configuration creation request"""

    pass


class ServiceConfigUpdate(BaseModel):
    """Service configuration update request"""

    enabled: bool | None = Field(None, description="Whether service is enabled")
    config: dict[str, Any] | None = Field(None, description="Service-specific configuration")
    pricing: dict[str, Any] | None = Field(None, description="Pricing configuration")
    capabilities: list[str] | None = Field(None, description="Service capabilities")
    max_concurrent: int | None = Field(None, ge=1, le=10, description="Maximum concurrent jobs")


class ServiceConfigResponse(ServiceConfigBase):
    """Service configuration response"""

    service_type: str = Field(..., description="Service type")
    created_at: datetime = Field(..., description="Creation time")
    updated_at: datetime = Field(..., description="Last update time")

    model_config = ConfigDict(from_attributes=True)
