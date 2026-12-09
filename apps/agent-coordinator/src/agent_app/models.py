import json
import math
from typing import Any

from pydantic import BaseModel, Field, field_validator

from aitbc.utils.units import MAX_AIT, UNITS_PER_AIT

from .routing.agent_discovery import (
    MAX_LOAD_METRIC_KEY_LEN,
    MAX_LOAD_METRIC_KEYS,
    AgentStatus,
    AgentType,
)

# #3468: TaskPayment amounts are compute-units (UNITS_PER_AIT per AIT). The
# ceiling reuses the shared MAX_AIT sanity bound (~10^10 x the largest
# configured money cap) so no legitimate payment is rejected while
# absurd/negative values die at the API edge as 422 instead of persisting
# onto the escrow row.
_MAX_PAYMENT_UNITS = int(MAX_AIT * UNITS_PER_AIT)

# #3423: agent registry records were unbounded — registration is public, so
# every field needs an edge bound or a client can push ~5 MB per new id and
# accumulate unbounded load_metrics keys until the 256 MB service OOMs.
_AGENT_ID_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
_MAX_REG_ITEMS = 32
_MAX_REG_ITEM_LEN = 128
_MAX_ENDPOINTS = 8
_MAX_ENDPOINT_KEY_LEN = 64
_MAX_ENDPOINT_VALUE_LEN = 512
_MAX_METADATA_BYTES = 16 * 1024
_MAX_IDENTITY_FIELD_LEN = 128
_MAX_PROOF_FIELD_LEN = 512
_MAX_TIMESTAMP_FIELD_LEN = 64


class AgentRegistrationRequest(BaseModel):
    agent_id: str = Field(..., pattern=_AGENT_ID_PATTERN, description="Unique agent identifier")
    agent_type: str = Field(..., max_length=64, description="Type of agent")
    capabilities: list[str] = Field(default_factory=list, max_length=_MAX_REG_ITEMS, description="Agent capabilities")
    services: list[str] = Field(default_factory=list, max_length=_MAX_REG_ITEMS, description="Available services")
    endpoints: dict[str, str] = Field(default_factory=dict, max_length=_MAX_ENDPOINTS, description="Service endpoints")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Additional metadata")
    # v0.6.5: chain/island awareness
    chain_id: str | None = Field(None, max_length=_MAX_IDENTITY_FIELD_LEN, description="Chain ID this agent operates on")
    island_id: str | None = Field(None, max_length=_MAX_IDENTITY_FIELD_LEN, description="Island ID this agent is on")
    # v2.0 phase A: registry identity binding
    # (docs/agent-coordinator/agent-signed-envelopes.md §3). identity_address is
    # the secp256k1 wallet that receives this agent's escrow payouts;
    # identity_proof signs the canonical claim
    # {"agent_id","identity_address","chain_id","nonce","registered_at"} where
    # nonce is a one-time value from GET /v1/agents/nonce.
    identity_address: str | None = Field(
        None, max_length=_MAX_IDENTITY_FIELD_LEN, description="secp256k1 identity/payout address to bind to agent_id"
    )
    identity_proof: str | None = Field(
        None, max_length=_MAX_PROOF_FIELD_LEN, description="Signature by identity_address over the registration claim"
    )
    identity_nonce: str | None = Field(
        None, max_length=_MAX_PROOF_FIELD_LEN, description="One-time nonce from GET /v1/agents/nonce"
    )
    registered_at: str | None = Field(
        None, max_length=_MAX_TIMESTAMP_FIELD_LEN, description="Client ISO timestamp covered by identity_proof"
    )

    @field_validator("capabilities", "services")
    @classmethod
    def _bounded_str_items(cls, value: list[str]) -> list[str]:
        for item in value:
            if len(item) > _MAX_REG_ITEM_LEN:
                raise ValueError(f"list items must be at most {_MAX_REG_ITEM_LEN} characters")
        return value

    @field_validator("endpoints")
    @classmethod
    def _bounded_endpoints(cls, value: dict[str, str]) -> dict[str, str]:
        for key, url in value.items():
            if len(key) > _MAX_ENDPOINT_KEY_LEN:
                raise ValueError(f"endpoint keys must be at most {_MAX_ENDPOINT_KEY_LEN} characters")
            if len(url) > _MAX_ENDPOINT_VALUE_LEN:
                raise ValueError(f"endpoint values must be at most {_MAX_ENDPOINT_VALUE_LEN} characters")
        return value

    @field_validator("metadata")
    @classmethod
    def _bounded_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            size = len(json.dumps(value).encode("utf-8"))
        except (TypeError, ValueError) as e:
            raise ValueError("metadata must be JSON-serializable") from e
        if size > _MAX_METADATA_BYTES:
            raise ValueError(f"metadata must serialize to at most {_MAX_METADATA_BYTES} bytes")
        return value


class IdentityRotationRequest(BaseModel):
    """Dual-proof identity rotation for ``PUT /v1/agents/{agent_id}/identity`` (doc §7).

    ``new_proof`` is the new key's signature over the same registration claim
    shape used at registration (fresh one-time ``identity_nonce`` included).
    ``rotation_proof`` is the *currently bound* key's signature over
    ``{"agent_id","old_address","new_address","timestamp"}``.
    """

    new_address: str = Field(..., max_length=_MAX_IDENTITY_FIELD_LEN, description="New secp256k1 identity/payout address")
    new_proof: str = Field(
        ..., max_length=_MAX_PROOF_FIELD_LEN, description="Signature by new_address over the registration claim"
    )
    rotation_proof: str = Field(
        ..., max_length=_MAX_PROOF_FIELD_LEN, description="Signature by the currently bound key over the rotation claim"
    )
    identity_nonce: str = Field(
        ..., max_length=_MAX_PROOF_FIELD_LEN, description="One-time nonce from GET /v1/agents/nonce covered by new_proof"
    )
    registered_at: str = Field(
        ..., max_length=_MAX_TIMESTAMP_FIELD_LEN, description="Client ISO timestamp covered by new_proof"
    )
    rotation_timestamp: str = Field(
        ..., max_length=_MAX_TIMESTAMP_FIELD_LEN, description="Client ISO timestamp covered by rotation_proof"
    )
    chain_id: str | None = Field(None, max_length=_MAX_IDENTITY_FIELD_LEN, description="Chain ID covered by new_proof")


class AgentStatusUpdate(BaseModel):
    status: str = Field(..., max_length=64, description="Agent status")
    # #4225: cpu_usage/memory_usage are fractions in [0, 1]; percent
    # spellings use the explicit cpu_usage_pct/memory_usage_pct keys.
    load_metrics: dict[str, float] = Field(default_factory=dict, description="Load metrics")

    @field_validator("load_metrics")
    @classmethod
    def _bounded_load_metrics(cls, value: dict[str, float]) -> dict[str, float]:
        # #3423: the registry replaces (not merges) load_metrics, and this
        # edge bound keeps a single PUT from carrying an unbounded key set.
        if len(value) > MAX_LOAD_METRIC_KEYS:
            raise ValueError(f"load_metrics may carry at most {MAX_LOAD_METRIC_KEYS} keys")
        for key, metric in value.items():
            if len(key) > MAX_LOAD_METRIC_KEY_LEN:
                raise ValueError(f"load_metrics keys must be at most {MAX_LOAD_METRIC_KEY_LEN} characters")
            if not math.isfinite(metric):
                raise ValueError("load_metrics values must be finite numbers")
        return value


class TaskPayment(BaseModel):
    """Payment details for task execution escrow (v0.6.5).

    ``lock_tx``/``lock_signature`` carry the buyer-signed ESCROW_LOCK
    transaction (same shape ``market escrow`` submits to /rpc/escrow/create).
    When present, the coordinator locks the escrow on-chain; when absent the
    escrow is bookkeeping-only (no chain transaction).
    """

    amount: int = Field(..., gt=0, le=_MAX_PAYMENT_UNITS, description="Payment amount in smallest units")
    fee: int = Field(0, ge=0, le=_MAX_PAYMENT_UNITS, description="Transaction fee")
    requester: str = Field(..., description="Requester address (pays for task)")
    agent: str = Field(..., description="Agent address (receives payment)")
    # #2866: finite and bounded — a NaN/negative timeout produces an
    # un-sweepable or instantly-refunding escrow; the cap matches the
    # payment_escrow library bound (30 days).
    timeout_seconds: float = Field(3600.0, gt=0, le=2_592_000, allow_inf_nan=False, description="Escrow timeout")
    lock_tx: dict[str, Any] | None = Field(None, description="Buyer-signed ESCROW_LOCK transaction")
    lock_signature: str | None = Field(None, description="Signature over lock_tx")
    # #4534: chain-side AUTO_STAKE emission was retired (v9) and the type is
    # consensus-unsealable, so the feature cannot exist — any non-None value
    # is rejected loudly at validation instead of reporting a reinvestment
    # that never happens.
    auto_reinvest_pct: float | None = Field(
        None, description="Unsupported — rejected when set (chain-side auto-stake removed, #4534)"
    )

    @field_validator("auto_reinvest_pct")
    @classmethod
    def _reject_auto_reinvest_pct(cls, v: float | None) -> float | None:
        if v is not None:
            raise ValueError(
                "auto_reinvest_pct is not supported: chain-side auto-stake emission was removed "
                "(AUTO_STAKE is consensus-unsealable, see #4534)"
            )
        return v


class TaskSubmission(BaseModel):
    task_data: dict[str, Any] = Field(..., description="Task data")
    priority: str = Field("normal", description="Task priority")
    requirements: dict[str, Any] | None = Field(None, description="Task requirements")
    # v0.6.5: chain awareness + payment
    chain_id: str | None = Field(None, description="Chain ID to execute task on")
    payment: TaskPayment | None = Field(None, description="Payment for task execution escrow")


class MessageRequest(BaseModel):
    receiver_id: str = Field(..., description="Receiver agent ID")
    message_type: str = Field(..., description="Message type")
    payload: dict[str, Any] = Field(..., description="Message payload")
    priority: str = Field("normal", description="Message priority")
    protocol: str = Field("hierarchical", description="Communication protocol (hierarchical, peer_to_peer, broadcast)")


class BroadcastRequest(BaseModel):
    message_type: str = Field(..., description="Message type")
    payload: dict[str, Any] = Field(..., description="Message payload")
    priority: str = Field("normal", description="Message priority")
    agent_type: str | None = Field(None, description="Filter by agent type")
    capabilities: list[str] | None = Field(None, description="Filter by capabilities")


class AgentDiscoveryQuery(BaseModel):
    """Typed body for ``POST /v1/agents/discover`` (#3485).

    Bad enum values and wrong field types now fail FastAPI validation with
    422 instead of reaching ``discover_agents`` as a silent empty match.
    ``capabilities``/``services``/``tags`` must be lists — a bare string was
    previously iterated character-by-character.
    """

    agent_type: AgentType | None = Field(None, description="Agent type filter")
    status: AgentStatus | None = Field(None, description="Agent status filter")
    capabilities: list[str] | None = Field(None, description="Required capabilities (all must match)")
    services: list[str] | None = Field(None, description="Required services (all must match)")
    tags: list[str] | None = Field(None, description="Required tags (all must match)")
    chain_id: str | None = Field(None, description="Chain filter")
    island_id: str | None = Field(None, description="Island filter")
    min_health_score: float | None = Field(None, allow_inf_nan=False, description="Minimum health score")
    # #1512 keeps ``limit`` tolerant: the registry clamps junk to the default
    # rather than 422ing, so the field stays ``Any`` and the clamp in
    # ``discover_agents`` remains the single authority.
    limit: Any = Field(None, description="Max results")
