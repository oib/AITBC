"""Dispute-related Pydantic models for RPC endpoints."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ..contracts.dispute_resolution import DisputeType


class _SignedDisputeMutation(BaseModel):
    """Wallet-signature proof fields shared by the dispute mutations (#3052).

    ``signature`` is a 65-byte secp256k1 signature over
    ``aitbc.blockchain.dispute_auth.dispute_sign_data`` for this route's
    action, binding the ``X-Wallet-Address`` claim, the posted payload,
    ``issued_at``, ``nonce`` and the serving node's ``chain_id`` (#3073).
    The proof fields are optional at the schema level
    so a missing proof reaches the auth helper and answers 401/403 with a
    useful detail instead of a bare 422.
    """

    signature: str | None = None
    issued_at: int | None = None
    nonce: str | None = None


class FileDisputeRequest(_SignedDisputeMutation):
    # agreement ids are uint256 on-chain (AIPowerRental.agreementCounter
    # starts at 0), so 0 is valid but negatives can never exist. True
    # existence lives in the coordinator/EVM agreement store — the node has
    # no registry to check against (#2288).
    # #5208: the length caps are the contract's own bounds — the model
    # answers 422 early instead of letting an oversized field reach the
    # state file.
    agreement_id: int = Field(ge=0)
    respondent: str
    dispute_type: str
    reason: str = Field(max_length=2048)
    evidence_hash: str = Field(max_length=256)

    @field_validator("dispute_type")
    @classmethod
    def _dispute_type_must_be_known(cls, value: str) -> str:
        """Reject unknown dispute types at the boundary (422) instead of
        letting ``DisputeType(value)`` raise inside the contract and
        surface as a 500 (#2288)."""
        valid = [t.value for t in DisputeType]
        if value not in valid:
            raise ValueError(f"invalid dispute_type {value!r}; expected one of: {', '.join(valid)}")
        return value


class FileDisputeResponse(BaseModel):
    dispute_id: int
    status: str
    timestamp: str


class SubmitEvidenceRequest(_SignedDisputeMutation):
    dispute_id: int
    # #5208: type/hash bounds mirror the contract (128/256); the text cap
    # itself is the contract's #5180 bound, mirrored here for an early 422.
    evidence_hash: str = Field(max_length=256)
    evidence_type: str = Field(max_length=128)
    description: str = Field(max_length=8192)


class SubmitEvidenceResponse(BaseModel):
    evidence_id: int
    status: str


class VerifyEvidenceRequest(_SignedDisputeMutation):
    dispute_id: int
    evidence_id: int
    verified: bool


class VerifyEvidenceResponse(BaseModel):
    status: str


class SubmitArbitrationVoteRequest(_SignedDisputeMutation):
    dispute_id: int
    vote: Literal["plaintiff", "defendant"]  # which side the vote favours
    reasoning: str
    confidence: int = Field(default=100, ge=0, le=100)


class SubmitArbitrationVoteResponse(BaseModel):
    status: str
    vote_id: int


class AuthorizeArbitratorRequest(_SignedDisputeMutation):
    arbitrator_address: str
    authorized: bool
    owner_signature: str | None = None


class AuthorizeArbitratorResponse(BaseModel):
    status: str


class ResolveEscalatedRequest(_SignedDisputeMutation):
    dispute_id: int
    winner: str  # "plaintiff" (initiator) or "defendant" (respondent) — the vote route's vocabulary
    resolution_reason: str
    owner_signature: str | None = None


class ResolveEscalatedResponse(BaseModel):
    status: str
    winner: str | None = None
    message: str = ""


class RevokeArbitratorRequest(_SignedDisputeMutation):
    arbitrator_address: str
    owner_signature: str | None = None


class RevokeArbitratorResponse(BaseModel):
    status: str


class GetDisputeResponse(BaseModel):
    dispute_id: int
    agreement_id: int
    plaintiff: str
    respondent: str
    dispute_type: str
    reason: str
    status: str
    created_at: str
    winner: str | None = None
    resolution_reason: str = ""
    is_escalated: bool = False
    evidence: list[dict[str, Any]] = []
    votes: list[dict[str, Any]] = []


class GetEvidenceResponse(BaseModel):
    evidence_id: int
    dispute_id: int
    evidence_hash: str
    evidence_type: str
    description: str
    submitted_by: str
    verified: bool
    created_at: str


class GetArbitrationVotesResponse(BaseModel):
    dispute_id: int
    votes: list[dict[str, Any]] = []
