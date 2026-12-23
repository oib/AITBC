"""
Decentralized Governance Models
Database models for agent DAO, voting, proposals, and governance analytics
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Float, Numeric, String, column, func
from sqlmodel import JSON, Column, Field, Index

from .base import GovernanceBase


class ProposalStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    SUCCEEDED = "succeeded"
    DEFEATED = "defeated"
    EXECUTED = "executed"
    # #2874: claimed-but-not-finished execution. execute_proposal moves
    # SUCCEEDED -> EXECUTING atomically before any side effect (chain tx,
    # parameter apply) so a concurrent racer loses before it can double-submit.
    EXECUTING = "executing"
    CANCELLED = "cancelled"
    # #1646: window ended without a close call. Tallies are frozen at
    # voting_ends either way; close_proposal still accepts EXPIRED and
    # resolves it to SUCCEEDED/DEFEATED.
    EXPIRED = "expired"


class VoteType(StrEnum):
    FOR = "for"
    AGAINST = "against"
    ABSTAIN = "abstain"


class GovernanceRole(StrEnum):
    MEMBER = "member"
    DELEGATE = "delegate"
    COUNCIL = "council"
    ADMIN = "admin"


class GovernanceProfile(GovernanceBase, table=True):
    """Profile for a participant in the AITBC DAO"""

    __tablename__ = "governance_profiles"

    profile_id: str = Field(primary_key=True, default_factory=lambda: f"gov_{uuid.uuid4().hex[:8]}")
    user_id: str = Field(unique=True, index=True)

    role: GovernanceRole = Field(default=GovernanceRole.MEMBER)
    voting_power: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    delegated_power: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))

    total_votes_cast: int = Field(default=0)
    proposals_created: int = Field(default=0)
    proposals_passed: int = Field(default=0)

    delegate_to: str | None = Field(default=None)

    joined_at: datetime = Field(default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True)))
    last_voted_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))


class Proposal(GovernanceBase, table=True):
    """A governance proposal submitted to the DAO"""

    __tablename__ = "proposals"
    __table_args__ = (
        Index("idx_proposals_status", "status"),
        Index("idx_proposals_voting_period", "voting_starts", "voting_ends"),
        Index("idx_proposals_proposer", "proposer_id"),
    )

    proposal_id: str = Field(primary_key=True, default_factory=lambda: f"prop_{uuid.uuid4().hex[:8]}")
    proposer_id: str = Field(foreign_key="governance_profiles.profile_id")

    title: str
    description: str
    category: str = Field(default="general")

    # v0.4.12 new fields
    proposal_type: str = Field(
        default="general"
    )  # market_rule, fee_structure, service_approval, protocol_upgrade, dispute_resolution, parameter_change
    proposal_value: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    quorum_required: Decimal = Field(default=Decimal("1000000"), sa_column=Column(Numeric(20, 8)))
    yes_votes: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    no_votes: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    execution_tx_hash: str | None = None
    execution_timestamp: datetime | None = None
    # #5126: when the execution claim (#2874) flipped the row to EXECUTING.
    # A crash mid-execute used to strand the row forever — close, execute and
    # the sweeps all leave EXECUTING alone. The recovery sweep reads this:
    # past the recovery limit it checks the chain and either stamps the row
    # (sealed) or releases it back to SUCCEEDED. NULL on pre-fix rows — they
    # are the stranded backlog the recovery exists to heal.
    execution_claimed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    proposal_metadata: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    # v0.7.3 on-chain governance fields
    chain_id: str = Field(default="ait-hub", index=True)
    block_height: int | None = Field(default=None)
    tx_hash: str | None = Field(default=None)  # GOVERNANCE_PROPOSE tx hash

    # V23-18: the block at which voting closes, recorded at creation. The execution
    # timelock runs from here, not from ``block_height`` — measuring it from proposal
    # creation makes the timelock overlap the voting period instead of following it, and
    # a timelock shorter than the voting window would then already be spent when voting
    # ends. Recorded rather than recomputed because the voting-period setting can change
    # between a proposal's creation and its execution.
    voting_ends_block: int | None = Field(default=None)

    # #5122: the chain height first observed at-or-after the wall-clock
    # ``voting_ends`` — the height at which voting *really* ended, as opposed
    # to the planned ``voting_ends_block``. The execution timelock counts from
    # here: the planned block assumes the configured cadence, and when the
    # fleet produces blocks faster the planned height is long past when voting
    # ends, so counting from it spends the timelock before it was meant to
    # start (emergency proposals executed the instant voting closed). Written
    # only when ``now >= voting_ends`` — never earlier than the true end by
    # construction, slightly later by observation lag, which is the safe
    # direction. First writer wins.
    voting_ended_height: int | None = Field(default=None)

    # Legacy fields (kept for compatibility)
    execution_payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    votes_for: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))  # Legacy alias for yes_votes
    votes_against: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))  # Legacy alias for no_votes
    votes_abstain: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    passing_threshold: float = Field(default=0.5)
    snapshot_block: int | None = Field(default=None)
    snapshot_timestamp: datetime | None = Field(default=None)

    status: ProposalStatus = Field(default=ProposalStatus.DRAFT, sa_column=Column(String(20)))

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True)))
    voting_starts: datetime = Field(sa_column=Column(DateTime(timezone=True)))
    voting_ends: datetime = Field(sa_column=Column(DateTime(timezone=True)))
    executed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True)))


class Vote(GovernanceBase, table=True):
    """A vote cast on a specific proposal"""

    __tablename__ = "votes"
    __table_args__ = (
        Index("idx_votes_proposal", "proposal_id"),
        Index("idx_votes_voter", "voter_id"),
        Index("idx_votes_delegated", "delegated_from"),
        # GOV-VOTE-RACE-1 (#1610): one vote per voter per proposal, enforced at
        # the DB level so concurrent create_vote calls cannot both land.
        # ``voter_id`` matching in the service is case-insensitive, so the
        # backstop keys on lower(voter_id) — a plain UNIQUE(proposal_id,
        # voter_id) would let "Voter"/"voter" racers through. Functional
        # indexes are supported by both SQLite (>=3.9) and PostgreSQL.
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
    # #3062: the on-chain address whose stake backing the tally re-verifies
    # at close — voter_id is a profile id and need not be an address.
    voter_address: str | None = None

    vote_type: VoteType = Field(sa_column=Column(String(20)))
    voting_power_used: Decimal = Field(sa_column=Column(Numeric(20, 8)))
    reason: str | None = None
    power_at_snapshot: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    delegated_power_at_snapshot: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))

    # v0.4.12 new fields
    voting_power: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))  # Token-weighted power used
    vote_weight: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))  # Calculated weight
    delegated_from: str | None = None  # For delegated votes
    signature: str | None = None  # 130 char ECDSA signature

    # v0.7.3 on-chain governance fields
    chain_id: str = Field(default="ait-hub", index=True)
    block_height: int | None = Field(default=None)
    tx_hash: str | None = Field(default=None)  # GOVERNANCE_VOTE tx hash

    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True)))


class Delegation(GovernanceBase, table=True):
    """Voting power delegation from one address to another"""

    __tablename__ = "delegations"
    __table_args__ = (
        Index("idx_delegations_delegator", "delegator_address"),
        Index("idx_delegations_delegate", "delegate_address"),
        Index("idx_delegations_active", "is_active"),
    )

    delegation_id: str = Field(primary_key=True, default_factory=lambda: f"del_{uuid.uuid4().hex[:8]}")
    delegator_address: str = Field(index=True)
    delegate_address: str = Field(index=True)
    voting_power: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    expires_at: datetime | None = None
    is_active: bool = Field(default=True)


class GovernanceToken(GovernanceBase, table=True):
    """Governance token holdings and voting power for an address"""

    __tablename__ = "governance_tokens"
    __table_args__ = (
        Index("idx_tokens_holder", "holder_address"),
        Index("idx_tokens_voting_power", "voting_power"),
    )

    token_id: str = Field(primary_key=True, default_factory=lambda: f"tok_{uuid.uuid4().hex[:8]}")
    holder_address: str = Field(unique=True, index=True)
    token_balance: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    staked_tokens: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    voting_power: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    rewards_claimed: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    rewards_pending: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    last_updated: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


class TokenStake(GovernanceBase, table=True):
    """Token staking for enhanced voting power"""

    __tablename__ = "token_stakes"
    __table_args__ = (
        Index("idx_stakes_staker", "staker_address"),
        Index("idx_stakes_active", "is_active"),
        Index("idx_stakes_unstake", "unstakes_at"),
    )

    stake_id: str = Field(primary_key=True, default_factory=lambda: f"stake_{uuid.uuid4().hex[:8]}")
    staker_address: str = Field(index=True)
    amount_staked: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    lock_period_days: int = Field(default=30)
    staked_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    unstakes_at: datetime | None = None
    is_active: bool = Field(default=True)
    rewards_earned: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))


class ProposalExecutionLog(GovernanceBase, table=True):
    """Log of proposal execution steps and results"""

    __tablename__ = "proposal_execution_log"
    __table_args__ = (
        Index("idx_exec_log_proposal", "proposal_id"),
        Index("idx_exec_log_status", "status"),
        Index("idx_exec_log_timestamp", "executed_at"),
    )

    log_id: str = Field(primary_key=True, default_factory=lambda: f"log_{uuid.uuid4().hex[:8]}")
    proposal_id: str = Field(foreign_key="proposals.proposal_id", index=True)
    execution_step: str
    status: str
    result: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    error_message: str | None = None
    executed_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


class DaoTreasury(GovernanceBase, table=True):
    """Record of the DAO's treasury funds and allocations"""

    __tablename__ = "dao_treasury"

    treasury_id: str = Field(primary_key=True, default="main_treasury")

    total_balance: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))
    allocated_funds: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(20, 8)))

    asset_breakdown: dict[str, float] = Field(default_factory=dict, sa_column=Column(JSON))

    last_updated: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


class UsedSignature(GovernanceBase, table=True):
    """One-shot signatures already consumed by a signed write route (#1132).

    The replay window used to live in a process-local dict, so a service
    restart reopened it: a captured signed stake/delegate body could be
    posted again inside the TTL. Persisting the signature makes the check
    survive restarts; ``expires_at`` carries the same window the in-memory
    map did.
    """

    __tablename__ = "used_signatures"

    signature: str = Field(primary_key=True)
    expires_at: float = Field(sa_column=Column(Float, nullable=False))
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


class TransparencyReport(GovernanceBase, table=True):
    """Automated transparency and analytics report for the governance system"""

    __tablename__ = "transparency_reports"

    report_id: str = Field(primary_key=True, default_factory=lambda: f"rep_{uuid.uuid4().hex[:8]}")
    period: str

    total_proposals: int
    passed_proposals: int
    active_voters: int
    total_voting_power_participated: Decimal = Field(sa_column=Column(Numeric(20, 8)))

    treasury_inflow: Decimal = Field(sa_column=Column(Numeric(20, 8)))
    treasury_outflow: Decimal = Field(sa_column=Column(Numeric(20, 8)))

    metrics: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
