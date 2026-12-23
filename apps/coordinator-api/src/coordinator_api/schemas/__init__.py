from __future__ import annotations

import re
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Optional

from aitbc_agent_core import get_active_brand
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..contexts.infrastructure.domain.miner import PROVIDER_KINDS
from ..custom_types import Constraints, JobState

_brand = get_active_brand()
# str() because the getattr fallback is the BrandSettings object itself, and both
# uses below are declared `str`.
brand_symbol = str(getattr(_brand, "token_symbol", _brand))

# Currencies the payments rail can actually settle. Shared by JobPaymentCreate
# (escrow creation) and JobCreate (submission-time validation) so a priced job
# with an unpayable currency is refused at submit instead of queueing a job
# that can never secure escrow.
ALLOWED_PAYMENT_CURRENCIES = ("AITBC", "ETH", "USDT")

# The active brand's token_symbol names the chain's native token on a
# white-label deploy, so it settles alongside the base currencies — without
# this a priced job defaults to e.g. HMS/DEMO and is refused at submit
# (#4138). Computed once at import, same as brand_symbol above.
SETTLEABLE_PAYMENT_CURRENCIES = frozenset({c.upper() for c in ALLOWED_PAYMENT_CURRENCIES} | {brand_symbol.upper()})


# Payment schemas
class JobPaymentCreate(BaseModel):
    """Request to create a payment for a job"""

    job_id: str = Field(..., min_length=1, max_length=128, description="Job identifier")
    amount: Decimal = Field(..., gt=Decimal("0"), le=Decimal("1000000"), description=f"Payment amount in {brand_symbol}")
    currency: str = Field(
        default=brand_symbol,
        validate_default=True,
        description="Payment currency",
    )
    payment_method: str = Field(default="aitbc_token", description="Payment method")
    escrow_timeout_seconds: int = Field(default=3600, ge=300, le=86400, description="Escrow timeout in seconds")
    buyer_address: str | None = Field(default=None, description="Customer wallet address for escrow")
    provider_address: str | None = Field(default=None, description="Provider wallet address for escrow")
    buyer_agent_id: str | None = Field(default=None, max_length=128, description="Agent id bound at escrow lock (buyer)")
    provider_agent_id: str | None = Field(default=None, max_length=128, description="Agent id bound at escrow lock (provider)")
    buyer_lock_signature: str | None = Field(default=None, description="Pre-signed ESCROW_LOCK transaction signature")
    buyer_lock_nonce: int | None = Field(default=None, description="Nonce used in the ESCROW_LOCK transaction")
    buyer_lock_fee: int | None = Field(default=None, description="Fee used in the ESCROW_LOCK transaction")
    market_job_id: str | None = Field(
        default=None,
        max_length=128,
        description="Market job id the buyer signed into the ESCROW_LOCK payload (#2326 alias binding)",
    )

    @model_validator(mode="after")
    def _lock_signature_needs_nonce(self):
        # ESCROW-LOCK-NONCE-1 (#807): a signature is over a concrete nonce; without it the
        # coordinator would guess the account nonce and the buyer's signature never verifies.
        if self.buyer_lock_signature and self.buyer_lock_nonce is None:
            raise ValueError("buyer_lock_nonce is required when buyer_lock_signature is given")
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_auto_reinvest_pct(cls, data):
        # #4534: chain-side AUTO_STAKE emission was retired (v9) and the type is
        # consensus-unsealable — reject loudly instead of accepting a reinvestment
        # promise that can never be kept.
        if isinstance(data, dict) and data.get("auto_reinvest_pct") is not None:
            raise ValueError(
                "auto_reinvest_pct is not supported: chain-side auto-stake emission was removed "
                "(AUTO_STAKE is consensus-unsealable, see #4534)"
            )
        return data

    # G1: the quote this amount came from, kept so a settlement can be audited against
    # what was advertised rather than only against what was charged.
    offer_id: str | None = Field(default=None, description="Market offer the amount was quoted from")
    offer_unit_price: Decimal | None = Field(default=None, description="Advertised price of one unit")
    offer_price_unit: str | None = Field(default=None, description="Unit the offer is priced in")
    offer_quantity: Decimal | None = Field(default=None, description="Units bought at the advertised price")
    # E1: fixed-duration GPU rental energy quote. When present, the amount and fee
    # are governed by the signed quote rather than by the display amount.
    protected: bool = Field(default=False, description="Whether this payment is a protected fixed-duration GPU rental")
    energy_quote: dict[str, Any] | None = Field(default=None, description="Signed energy quote for protected rentals")
    # EVM settlement data. When the buyer funds a protected rental directly on
    # the EVM chain, the CLI forwards the confirmed transaction hash and the
    # agreement/escrow id so the coordinator can verify and record it.
    evm_tx_hash: str | None = Field(default=None, description="Confirmed EVM transaction hash for the protected rental")
    evm_agreement_id: int | None = Field(default=None, description="AIPowerRental agreement id (EVM rail)")
    evm_escrow_id: int | None = Field(default=None, description="EscrowService escrow id (EVM rail)")

    @field_validator("job_id")
    @classmethod
    def validate_job_id(cls, v: str) -> str:
        """Validate job ID format to prevent injection attacks"""
        if not re.match(r"^[a-zA-Z0-9\-_]+$", v):
            raise ValueError("Job ID contains invalid characters")
        return v

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, v: Decimal) -> Decimal:
        """Validate and round payment amount"""
        if v < Decimal("0.0001"):
            raise ValueError("Minimum payment amount is 0.0001 AITBC")
        return round(v, 8)  # Prevent floating point precision issues

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        """Validate currency code"""
        if v.upper() not in SETTLEABLE_PAYMENT_CURRENCIES:
            raise ValueError(f"Currency must be one of: {sorted(SETTLEABLE_PAYMENT_CURRENCIES)}")
        return v.upper()


class JobPaymentView(BaseModel):
    """Payment information for a job"""

    job_id: str
    payment_id: str
    amount: Decimal
    currency: str
    status: str
    payment_method: str
    escrow_address: str | None = None
    refund_address: str | None = None
    created_at: datetime
    updated_at: datetime
    released_at: datetime | None = None
    refunded_at: datetime | None = None
    transaction_hash: str | None = None
    refund_transaction_hash: str | None = None
    # #2359: the sealed ESCROW_LOCK tx — transaction_hash is the release tx.
    escrow_tx_hash: str | None = None
    protected: bool = False
    energy_quote_id: str | None = None
    energy_buyer_charge_units: int | None = None
    energy_net_floor_units: int | None = None
    # #2358: buyer-safe reason a payment failed to secure its escrow
    # (meta_data.escrow_error); null unless status == "failed".
    payment_error: str | None = None


class PaymentRequest(BaseModel):
    """Request to pay for a job"""

    job_id: str = Field(..., min_length=1, max_length=128, description="Job identifier")
    amount: Decimal = Field(..., gt=Decimal("0"), le=Decimal("1000000"), description="Payment amount")
    currency: str = Field(default="ETH", description="Payment currency")
    refund_address: str | None = Field(None, min_length=1, max_length=255, description="Refund address")

    @field_validator("job_id")
    @classmethod
    def validate_job_id(cls, v: str) -> str:
        """Validate job ID format"""
        if not re.match(r"^[a-zA-Z0-9\-_]+$", v):
            raise ValueError("Job ID contains invalid characters")
        return v

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, v: Decimal) -> Decimal:
        """Validate payment amount"""
        if v < Decimal("0.0001"):  # Minimum ETH amount
            raise ValueError("Minimum payment amount is 0.0001 ETH")
        return round(v, 8)

    @field_validator("refund_address")
    @classmethod
    def validate_refund_address(cls, v: str | None) -> str | None:
        """Validate refund address format"""
        if v is None:
            return v
        # Basic Ethereum / AITBC address validation
        if not re.match(r"^0x[a-fA-F0-9]{40}$", v):
            raise ValueError("Invalid Ethereum address format")
        return v


class PaymentReceipt(BaseModel):
    """Receipt for a payment"""

    payment_id: str
    job_id: str
    amount: Decimal
    currency: str
    status: str
    transaction_hash: str | None = None
    created_at: datetime
    verified_at: datetime | None = None


class EscrowRelease(BaseModel):
    """Request to release escrow payment"""

    job_id: str
    payment_id: str
    reason: str | None = None


class RefundRequest(BaseModel):
    """Request to refund a payment"""

    job_id: str
    payment_id: str
    reason: str


# User management schemas
class UserCreate(BaseModel):
    email: str
    username: str
    password: str | None = None
    wallet_address: str
    nonce: str
    signature: str


class UserLogin(BaseModel):
    wallet_address: str
    nonce: str
    signature: str


class UserNonceRequest(BaseModel):
    wallet_address: str


class UserNonceResponse(BaseModel):
    wallet_address: str
    nonce: str
    expires_at: int


class UserProfile(BaseModel):
    user_id: str
    email: str
    username: str
    created_at: str
    session_token: str | None = None


class UserBalance(BaseModel):
    user_id: str
    address: str
    balance: Decimal
    updated_at: str | None = None


class Transaction(BaseModel):
    id: str
    type: str
    status: str
    amount: Decimal
    fee: Decimal
    description: str | None
    created_at: str
    confirmed_at: str | None = None


class TransactionHistory(BaseModel):
    user_id: str
    transactions: list[Transaction]
    total: int


class ExchangePaymentRequest(BaseModel):
    """Request for ETH exchange payment"""

    user_id: str = Field(..., min_length=1, max_length=128, description="User identifier")
    aitbc_amount: Decimal = Field(..., gt=0, le=1_000_000, description="AITBC amount to exchange")
    eth_amount: Decimal = Field(..., gt=0, le=10000, description="ETH amount to receive")

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        """Validate user ID format"""
        if not re.match(r"^[a-zA-Z0-9\-_]+$", v):
            raise ValueError("User ID contains invalid characters")
        return v

    @field_validator("aitbc_amount")
    @classmethod
    def validate_aitbc_amount(cls, v: float) -> float:
        """Validate AITBC amount"""
        if v < 0.01:
            raise ValueError("Minimum AITBC amount is 0.01")
        return round(v, 8)

    @field_validator("eth_amount")
    @classmethod
    def validate_eth_amount(cls, v: float) -> float:
        """Validate ETH amount"""
        if v < 0.0001:
            raise ValueError("Minimum ETH amount is 0.0001")
        return round(v, 8)

    @model_validator(mode="after")
    def validate_exchange_ratio(self) -> ExchangePaymentRequest:
        """Validate that the exchange ratio is reasonable"""
        if self.aitbc_amount > 0 and self.eth_amount > 0:
            ratio = self.aitbc_amount / self.eth_amount
            # AITBC/ETH ratio should be reasonable (e.g., 1,000 AITBC = 1 ETH)
            if ratio < 10 or ratio > 100000:
                raise ValueError("Exchange ratio is outside reasonable bounds")
        return self


class ExchangePaymentResponse(BaseModel):
    payment_id: str
    user_id: str
    aitbc_amount: Decimal
    eth_amount: Decimal
    payment_address: str
    status: str
    created_at: int
    expires_at: int


class ExchangeRatesResponse(BaseModel):
    eth_to_aitbc: Decimal
    aitbc_to_eth: Decimal
    fee_percent: float


class PaymentStatusResponse(BaseModel):
    payment_id: str
    user_id: str
    aitbc_amount: Decimal
    eth_amount: Decimal
    payment_address: str
    status: str
    created_at: int
    expires_at: int
    confirmations: int = 0
    tx_hash: str | None = None
    confirmed_at: int | None = None


class MarketStatsResponse(BaseModel):
    price: Decimal
    price_change_24h: Decimal
    daily_volume: Decimal
    daily_volume_eth: Decimal
    total_payments: int
    pending_payments: int


class JobCreate(BaseModel):
    payload: dict[str, Any]
    constraints: Constraints = Field(default_factory=Constraints)
    # Upper bound is applied on the public submit path (client.py passes
    # settings.job_ttl_seconds as create_job's ttl_cap) — internal callers
    # (market_gpu duration-proportional TTLs, services.py renders) legitimately
    # exceed it, so the schema itself only enforces positivity.
    ttl_seconds: int = Field(default=900, ge=1)
    payment_amount: Decimal | None = None  # Amount to pay for the job
    payment_currency: str = brand_symbol  # Jobs paid with network tokens
    buyer_address: str | None = None  # Customer wallet address for escrow
    provider_address: str | None = None  # Provider wallet address for escrow
    buyer_lock_signature: str | None = None  # Pre-signed ESCROW_LOCK transaction signature
    buyer_lock_nonce: int | None = None  # Nonce used in the ESCROW_LOCK transaction
    buyer_lock_fee: int | None = None  # Fee used in the ESCROW_LOCK transaction

    @model_validator(mode="after")
    def _lock_signature_needs_nonce(self):
        # ESCROW-LOCK-NONCE-1 (#807): see JobPaymentCreate.
        if self.buyer_lock_signature and self.buyer_lock_nonce is None:
            raise ValueError("buyer_lock_nonce is required when buyer_lock_signature is given")
        return self

    # G1: the market listing this job is bought against. When set, the offer
    # decides the price and the payee, and a payment_amount or provider_address that
    # disagrees with it is refused rather than quietly preferred.
    offer_id: str | None = Field(default=None, description="Market offer this job is bought against")
    offer_quantity: Decimal = Field(
        default=Decimal("1"),
        gt=Decimal("0"),
        description="How many of the offer's price_unit are being bought",
    )

    @model_validator(mode="after")
    def validate_priced_currency(self) -> JobCreate:
        """A priced job must name a settleable currency.

        Without this, ``POST /v1/jobs`` accepts e.g. ``--currency FOO``, the
        job queues with ``payment_status=pending``, and the later
        ``POST /v1/payments`` 422s — leaving a job the dispatch gate holds
        forever (G4: only ``escrowed`` dispatches). Fail at submit instead.
        """
        if self.payment_amount is not None and self.payment_amount > 0:
            if self.payment_currency.upper() not in SETTLEABLE_PAYMENT_CURRENCIES:
                raise ValueError(f"payment_currency must be one of: {sorted(SETTLEABLE_PAYMENT_CURRENCIES)}")
        return self


class JobView(BaseModel):
    # v0.24.0: include payload and result so dashboards can show model and output
    job_id: str
    state: JobState
    assigned_miner_id: str | None = None
    requested_at: datetime | None = None
    expires_at: datetime | None = None
    error: str | None = None
    payment_id: str | None = None
    payment_status: str | None = None
    # G1: the offer that priced and routed this job, surfaced so clients can audit it.
    offer_id: str | None = None
    offer_unit_price: Decimal | None = None
    offer_price_unit: str | None = None
    offer_quantity: Decimal | None = None
    zk_status: str | None = None
    payment_amount: Decimal | None = None
    payment_token: str | None = None
    provider_address: str | None = None
    buyer_address: str | None = None
    node_wallet_address: str | None = None
    payload: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    zk_proof_id: str | None = None
    # G3: when the held escrow releases on its own if the customer says nothing.
    acceptance_deadline: datetime | None = None
    # #2359: the sealed ESCROW_LOCK tx and the release tx, so `ai status`
    # can show the money movement instead of None.
    escrow_tx_hash: str | None = None
    release_tx_hash: str | None = None
    # #2358: why the linked payment failed to secure its escrow, so clients
    # can show the reason instead of a bare payment_status="failed".
    payment_error: str | None = None


class JobRejection(BaseModel):
    """A customer's refusal of a delivered result."""

    reason: str = Field(min_length=1, max_length=500, description="Why the result is being refused")


class DisputeResolution(BaseModel):
    """An operator's or arbiter's ruling on a disputed payment."""

    outcome: Literal["refund", "release"] = Field(description="Whether the escrow returns to the buyer or pays the provider")
    reason: str = Field(min_length=1, max_length=500, description="The ruling, recorded on the settlement")


class RefundDecisionWithdrawal(BaseModel):
    """#5205: an operator's withdrawal of a stored refund decision that was
    refused for good — the reason is required because the withdrawal
    re-enables release paths over a recorded ruling."""

    reason: str = Field(min_length=1, max_length=500, description="Why the decision is withdrawn")


class JobResult(BaseModel):
    result: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None


class MinerRegister(BaseModel):
    capabilities: dict[str, Any]
    concurrency: int = Field(default=1, ge=1, le=64)
    region: str | None = None
    # #3133 MKT-PROVTYPE-1: compute_gpu | software_service | hybrid. Optional —
    # when omitted the service derives it from capabilities (explicit
    # capabilities["provider_kind"] wins over inference).
    provider_kind: str | None = Field(default=None, description="Provider kind: compute_gpu, software_service, or hybrid")
    # G2: the address escrow releases pay out to. A miner that declares none cannot
    # be matched against an escrow's provider and so will not be given escrowed work.
    wallet_address: str | None = Field(default=None, description="Payout wallet address for escrow releases")

    @field_validator("provider_kind")
    @classmethod
    def _valid_provider_kind(cls, value: str | None) -> str | None:
        if value is not None and value not in PROVIDER_KINDS:
            raise ValueError(f"provider_kind must be one of {sorted(PROVIDER_KINDS)}")
        return value


class MinerHeartbeat(BaseModel):
    inflight: int = 0
    # #4301: only the two states the fleet actually uses — an arbitrary
    # status string previously let a miner write values no consumer filters
    # on (every ONLINE check is an equality match).
    status: Literal["ONLINE", "OFFLINE"] = "ONLINE"
    metadata: dict[str, Any] = Field(default_factory=dict)
    architecture: str | None = None
    edge_optimized: bool | None = None
    network_latency_ms: float | None = None


class PollRequest(BaseModel):
    max_wait_seconds: int = 15


class AssignedGpuCompute(BaseModel):
    """#2317: rental-window fields for a gpu_compute job in dispatch shape.

    ``started_at`` is when the job entered RUNNING (epoch seconds);
    ``duration_seconds`` the purchased rental; ``rental_deadline`` the
    coordinator's hard cutoff (``started_at + duration + slack``). A restarted
    miner holds only ``started_at + duration_seconds - now`` instead of the
    full duration again. All None-able for rows claimed before started_at
    existed — the miner then falls back to ``expires_at``.
    """

    started_at: float | None = None
    duration_seconds: float | None = None
    rental_deadline: float | None = None


class AssignedJob(BaseModel):
    job_id: str
    payload: dict[str, Any]
    constraints: Constraints
    expires_at: float | None = Field(
        default=None,
        description="The job's deadline as Unix epoch seconds; a miner stops holding a long-running job once it passes.",
    )
    gpu_compute: AssignedGpuCompute | None = Field(
        default=None,
        description="gpu_compute rental window (started_at/duration/rental_deadline); None for other job types.",
    )


# JOBRESULT-FREEFORM-1 (#1816): miners used to submit arbitrary JSON in
# ``result``/``metrics``; unknown keys now fail validation at the HTTP boundary.
JobSubmitOutput = str | int | float | bool | dict[str, Any] | list[Any] | None


class JobSubmitGpuSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    utilization: int | None = None
    memory_used_mb: int | None = None
    memory_total_mb: int | None = None


class JobSubmitResultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    output: JobSubmitOutput = None
    result: str | None = None
    response: str | None = None
    prompt: str | None = None
    input: str | None = None
    text: str | None = None
    error: str | None = None
    execution_time: float | None = Field(default=None, ge=0)
    execution_time_ms: int | None = Field(default=None, ge=0)
    duration: float | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    duration_seconds: float | None = Field(default=None, ge=0)
    requested_seconds: float | None = Field(default=None, ge=0)
    gpu_used: bool | None = None
    model: str | None = None
    model_id: str | None = None
    transcription: str | None = None
    tokens_processed: int | None = Field(default=None, ge=0)
    task: str | None = None
    gpu_start: JobSubmitGpuSnapshot | None = None
    gpu_end: JobSubmitGpuSnapshot | None = None
    output_format: str | None = None
    output_path: str | None = None
    output_size_bytes: int | None = Field(default=None, ge=0)
    ipfs_cid: str | None = None
    output_file: str | None = None
    stdout: str | None = None
    stderr: str | None = None
    backend: str | None = None
    tokens_used: int | None = Field(default=None, ge=0)
    unit_type: str | None = None
    units: float | None = Field(default=None, ge=0)
    unit_price: Decimal | None = Field(default=None, ge=0)
    price: Decimal | None = Field(default=None, ge=0)
    aitbc_earned: Decimal | None = Field(default=None, ge=0)
    cost: Decimal | None = Field(default=None, ge=0)


class JobSubmitMetricsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    duration_ms: int | None = Field(default=None, ge=0)
    duration_seconds: float | None = Field(default=None, ge=0)
    compute_time: float | None = Field(default=None, ge=0)
    gpu_utilization: int | None = Field(default=None, ge=0, le=100)
    memory_used: int | None = Field(default=None, ge=0)
    memory_peak: int | None = Field(default=None, ge=0)
    unit_type: str | None = None
    units: float | None = Field(default=None, ge=0)
    unit_price: Decimal | None = Field(default=None, ge=0)
    price: Decimal | None = Field(default=None, ge=0)
    aitbc_earned: Decimal | None = Field(default=None, ge=0)
    cost: Decimal | None = Field(default=None, ge=0)
    completed_at: float | None = Field(default=None, ge=0)
    tokens_used: int | None = Field(default=None, ge=0)
    gpu_seconds: float | None = Field(default=None, ge=0)


class JobResultSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: JobSubmitResultBody
    metrics: JobSubmitMetricsBody = Field(default_factory=JobSubmitMetricsBody)


class JobFailSubmit(BaseModel):
    error_code: str
    error_message: str
    metrics: dict[str, Any] = Field(default_factory=dict)


class MarketOfferView(BaseModel):
    id: str
    provider: str
    provider_kind: str = "compute_gpu"
    capacity: int
    price: Decimal
    sla: str
    status: str
    created_at: datetime
    gpu_model: str | None = None
    gpu_memory_gb: int | None = None
    disk_quota_mb: int | None = None
    gpu_count: int | None = 1
    cuda_version: str | None = None
    price_per_hour: Decimal | None = None
    region: str | None = None
    attributes: dict[str, Any] | None = None


class MarketStatsView(BaseModel):
    totalOffers: int
    openCapacity: int
    averagePrice: Decimal
    activeBids: int


# Bids deprecated in v0.4.7 - GPU-only market removed
# MarketBidRequest and MarketBidView no longer available


class BlockSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    height: int
    hash: str
    timestamp: datetime
    txCount: int
    proposer: str


class BlockListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[BlockSummary]
    next_offset: str | int | None = None


class TransactionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    hash: str
    block: str | int
    from_address: str = Field(alias="from")
    to_address: str | None = Field(default=None, alias="to")
    value: str
    status: str


class TransactionListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[TransactionSummary]
    next_offset: str | int | None = None


class AddressSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    address: str
    balance: str
    txCount: int
    lastActive: datetime
    recentTransactions: list[str] | None = Field(default=None)


class AddressListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[AddressSummary]
    next_offset: str | int | None = None


class ReceiptSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    receiptId: str
    jobId: str | None = None
    miner: str
    coordinator: str
    issuedAt: datetime
    status: str
    payload: dict[str, Any] | None = None


class ReceiptListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    jobId: str
    items: list[ReceiptSummary]


class Receipt(BaseModel):
    """Receipt model for zk-proof generation"""

    receiptId: str
    miner: str
    coordinator: str
    issuedAt: datetime
    status: str
    payload: dict[str, Any] | None = None


class PruneOrphanPaymentsBody(BaseModel):
    """Admin request to mark displaced ``job_payments`` siblings (B6)."""

    job_ids: list[str] | None = None
    scan_all: bool = False
    limit: int = Field(default=100, ge=1, le=1000)
    execute: bool = Field(
        default=False,
        description="When true, apply status/meta updates. Default is dry-run only.",
    )
