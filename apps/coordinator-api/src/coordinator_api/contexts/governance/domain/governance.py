"""
Decentralized Governance Models
Database models for agent DAO, voting, proposals, and governance analytics
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import column, func
from sqlmodel import JSON, Column, Field, Index, SQLModel


class ProposalStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    SUCCEEDED = "succeeded"
    DEFEATED = "defeated"
    EXECUTED = "executed"
    CANCELLED = "cancelled"


class VoteType(StrEnum):
    FOR = "for"
    AGAINST = "against"
    ABSTAIN = "abstain"


class GovernanceRole(StrEnum):
    MEMBER = "member"
    DELEGATE = "delegate"
    COUNCIL = "council"
    ADMIN = "admin"


class GovernanceProfile(SQLModel, table=True):
    """Profile for a participant in the AITBC DAO"""

    __tablename__ = "governance_profiles"

    profile_id: str = Field(primary_key=True, default_factory=lambda: f"gov_{uuid.uuid4().hex[:8]}")
    user_id: str = Field(unique=True, index=True)

    role: GovernanceRole = Field(default=GovernanceRole.MEMBER)
    voting_power: float = Field(default=0.0)  # Calculated based on staked AITBC and reputation
    delegated_power: float = Field(default=0.0)  # Power delegated to them by others

    total_votes_cast: int = Field(default=0)
    proposals_created: int = Field(default=0)
    proposals_passed: int = Field(default=0)

    delegate_to: str | None = Field(default=None)  # Profile ID they delegate their vote to

    joined_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_voted_at: datetime | None = None


class RegionalCouncil(SQLModel, table=True):
    """A regional governance council for multi-jurisdictional DAO operations"""

    __tablename__ = "regional_councils"

    council_id: str = Field(primary_key=True, default_factory=lambda: f"council_{uuid.uuid4().hex[:8]}")
    region: str = Field(index=True)
    council_name: str = Field(max_length=200)
    jurisdiction: str = Field(max_length=200)
    members: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    budget_allocation: Decimal = Field(default=Decimal("0"), max_digits=20, decimal_places=8)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Proposal(SQLModel, table=True):
    """A governance proposal submitted to the DAO"""

    __tablename__ = "proposals"

    proposal_id: str = Field(primary_key=True, default_factory=lambda: f"prop_{uuid.uuid4().hex[:8]}")
    proposer_id: str = Field(foreign_key="governance_profiles.profile_id")
    council_id: str | None = Field(default=None, index=True)

    title: str = Field(max_length=200)
    description: str = Field(max_length=255)
    category: str = Field(default="general")  # parameters, funding, protocol, market

    execution_payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    status: ProposalStatus = Field(default=ProposalStatus.DRAFT)

    votes_for: float = Field(default=0.0)
    votes_against: float = Field(default=0.0)
    votes_abstain: float = Field(default=0.0)

    quorum_required: float = Field(default=0.0)
    passing_threshold: float = Field(default=0.5)  # Usually 50%

    snapshot_block: int | None = Field(default=None)
    snapshot_timestamp: datetime | None = Field(default=None)

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    voting_starts: datetime
    voting_ends: datetime
    executed_at: datetime | None = None


class Vote(SQLModel, table=True):
    """A vote cast on a specific proposal"""

    __tablename__ = "votes"
    __table_args__ = (
        # #4408 (AUDIT-VAR-COORD-GOV-VOTE-DEDUPE-AND-TALLY-RACE-1, same fix as
        # apps/governance #1610/#3064): one vote per voter per proposal at the
        # DB level so concurrent casts cannot both land. voter_id matching in
        # the service is case-insensitive, so the backstop keys on
        # lower(voter_id) — a plain UNIQUE(proposal_id, voter_id) would let
        # "Voter"/"voter" racers through.
        Index(
            "uq_votes_proposal_voter_ci",
            "proposal_id",
            func.lower(column("voter_id")),
            unique=True,
        ),
    )

    vote_id: str = Field(primary_key=True, default_factory=lambda: f"vote_{uuid.uuid4().hex[:8]}")
    proposal_id: str = Field(foreign_key="proposals.proposal_id", index=True)
    voter_id: str = Field(foreign_key="governance_profiles.profile_id")

    vote_type: VoteType
    voting_power_used: float
    reason: str | None = None
    power_at_snapshot: float = Field(default=0.0)
    delegated_power_at_snapshot: float = Field(default=0.0)

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DaoTreasury(SQLModel, table=True):
    """Record of the DAO's treasury funds and allocations"""

    __tablename__ = "dao_treasury"

    treasury_id: str = Field(primary_key=True, default="main_treasury")

    total_balance: Decimal = Field(default=Decimal("0.0"), max_digits=20, decimal_places=8)
    allocated_funds: Decimal = Field(default=Decimal("0.0"), max_digits=20, decimal_places=8)

    asset_breakdown: dict[str, float] = Field(default_factory=dict, sa_column=Column(JSON))

    last_updated: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TransparencyReport(SQLModel, table=True):
    """Automated transparency and analytics report for the governance system"""

    __tablename__ = "transparency_reports"

    report_id: str = Field(primary_key=True, default_factory=lambda: f"rep_{uuid.uuid4().hex[:8]}")
    period: str  # e.g., "2026-Q1", "2026-02"

    total_proposals: int
    passed_proposals: int
    active_voters: int
    total_voting_power_participated: float

    treasury_inflow: float
    treasury_outflow: float

    metrics: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def effective_voting_power(profile: "GovernanceProfile") -> float:
    """Power a profile may actually vote with.

    A profile that has delegated (``delegate_to`` set) parks its own
    ``voting_power`` at the delegatee — it keeps the stake record but must
    not also count it (#1878). ``delegated_power`` is what others parked
    here and always counts.
    """
    own = 0.0 if profile.delegate_to else (profile.voting_power or 0.0)
    return own + (profile.delegated_power or 0.0)


# #4930: the zero-power refusal must name remedies that actually work.
# Coordinator DAO weight lives on GovernanceProfile — it is admin-granted
# (POST /governance/profiles/{id}/voting-power, #2337) or received by
# delegation (POST /governance/profiles/{id}/delegate). `aitbc governance
# stake` writes token_stakes on the separate governance service and does
# NOT feed these votes — naming it sent players down a dead end.
NO_VOTING_POWER_DETAIL = (
    "voter has no voting power — DAO weight comes from the voter's governance "
    "profile, which an admin sets (`aitbc governance profile power --profile-id "
    "<id> --voting-power N`; profile id via `aitbc governance profile show "
    "--user-id <sub>`) or a powered profile delegates to (`aitbc governance "
    "profile delegate`); `aitbc governance stake` counts only for on-chain "
    "governance, not coordinator votes"
)


__all__ = [
    "DaoTreasury",
    "GovernanceProfile",
    "GovernanceRole",
    "NO_VOTING_POWER_DETAIL",
    "Proposal",
    "ProposalStatus",
    "TransparencyReport",
    "Vote",
    "VoteType",
    "effective_voting_power",
]
