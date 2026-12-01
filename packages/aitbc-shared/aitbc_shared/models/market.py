"""
Shared Market ORM Models
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, Column, Numeric
from sqlmodel import Field, SQLModel


class MarketOffer(SQLModel, table=True):
    """Market offer for GPU/compute resources"""

    __tablename__ = "marketplaceoffer"
    __table_args__ = {"extend_existing": True}

    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True)
    provider: str | None = Field(default=None, index=True)
    # #3133 MKT-PROVTYPE-1: compute_gpu | software_service | hybrid — mirrors
    # the provider Miner row's kind so offers are queryable by provider type.
    provider_kind: str = Field(default="compute_gpu", index=True)
    capacity: int = Field(default=0, nullable=False)
    price: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8), nullable=False))
    sla: str = Field(default="")
    status: str = Field(default="available", max_length=20, index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), nullable=False, index=True)
    attributes: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # GPU-specific fields
    gpu_model: str | None = Field(default=None, index=True)
    gpu_memory_gb: int | None = Field(default=None)
    disk_quota_mb: int | None = Field(default=None)  # Per-customer disk quota, e.g. 100 for IPFS
    gpu_count: int | None = Field(default=1)
    cuda_version: str | None = Field(default=None)
    price_per_hour: Decimal | None = Field(default=None, sa_column=Column(Numeric(20, 8)))
    region: str | None = Field(default=None, index=True)
    # v0.6.6: Chain awareness — which chain this offer is on
    chain_id: str | None = Field(default=None, index=True)
    # #1554: optional listing expiry — NULL means the offer does not expire
    # (backward compatible). The market sweeper flips past-due AVAILABLE
    # offers to 'expired'; booked/reserved/in_use rows are untouched.
    expires_at: datetime | None = Field(default=None, index=True)
    # E1: resource binding for fixed-duration GPU energy-floor quotes.
    resource_id: str | None = Field(default=None)
    model_id: str | None = Field(default=None)
    protected: bool = Field(default=False)
    energy_quote_snapshot: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
