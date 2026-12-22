"""Grant proposal domain models for DAO grant disbursement."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, Column, Numeric, UniqueConstraint
from sqlmodel import Field, SQLModel


class GrantStatus(StrEnum):
    """Lifecycle status of a grant proposal."""

    DRAFT = "draft"
    SUBMITTED = "submitted"
    VOTING = "voting"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class MilestoneStatus(StrEnum):
    """Lifecycle status of a grant milestone."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    DISBURSING = "disbursing"
    PAID = "paid"


class GrantProposal(SQLModel, table=True):
    """A DAO grant proposal submitted by a developer."""

    __tablename__ = "grant_proposal"

    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True)
    developer_id: str = Field(foreign_key="developer.id", index=True)
    title: str = Field()
    description: str = Field()
    requested_amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(28, 18)))
    approved_amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(28, 18)))
    disbursed_amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(28, 18)))
    payout_reserved_amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(28, 18), nullable=False))
    status: GrantStatus = Field(default=GrantStatus.DRAFT, index=True)
    votes_for: float = Field(default=0.0)
    votes_against: float = Field(default=0.0)
    votes_abstain: float = Field(default=0.0)
    quorum: float = Field(default=0.0)
    passing_threshold: float = Field(default=0.5)
    voting_starts: datetime | None = None
    voting_ends: datetime | None = None
    executed_at: datetime | None = None
    proposal_metadata: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class GrantVote(SQLModel, table=True):
    """One voter's vote on one grant — the uniqueness is database-enforced (#5056).

    One-vote-per-voter used to ride in ``proposal_metadata.voters`` — a JSON blob
    checked and extended in memory. The counter increment was atomic SQL-side but
    the uniqueness check was not: two parallel votes from one voter both read
    pre-vote metadata, both passed, and both counted. This table makes the rule a
    unique constraint the insert and the counter increment share one transaction
    with, so the loser's whole vote rolls back. Rows are written going forward;
    votes already recorded in pre-fix ``proposal_metadata`` stay enforced by a
    read-compat check in the service.
    """

    __tablename__ = "grant_vote"
    __table_args__ = (UniqueConstraint("grant_id", "voter_id", name="uq_grant_vote_grant_voter"),)

    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True)
    grant_id: str = Field(foreign_key="grant_proposal.id", index=True)
    voter_id: str = Field(index=True)
    vote: str = Field()
    voting_power: float = Field(default=0.0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class GrantMilestone(SQLModel, table=True):
    """A milestone within a grant proposal."""

    __tablename__ = "grant_milestone"

    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True)
    grant_id: str = Field(foreign_key="grant_proposal.id", index=True)
    title: str = Field()
    description: str = Field()
    amount: Decimal = Field(default=Decimal("0"), sa_column=Column(Numeric(28, 18)))
    status: MilestoneStatus = Field(default=MilestoneStatus.PENDING, index=True)
    due_date: datetime | None = None
    completed_at: datetime | None = None
    evidence: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
