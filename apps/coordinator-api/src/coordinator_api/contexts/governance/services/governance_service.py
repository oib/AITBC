"""
Governance Service - On-chain proposal and voting system

Provides:
- Proposal creation
- Voting with stake-weighted power
- Proposal execution
- Governance parameters
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4


def _utc_now() -> datetime:
    """Return a naive UTC timestamp (SQLite-friendly)."""
    return datetime.now(UTC).replace(tzinfo=None)


class DuplicateVoteError(ValueError):
    """One vote per voter per proposal (#4408).

    Raised by both the sequential duplicate scan and the unique-index
    backstop so callers see one error; subclasses ValueError so existing
    ``except ValueError`` handlers keep working.
    """


# Name of the unique index on votes(proposal_id, lower(voter_id)) — the DB
# backstop for the check-then-insert duplicate scan (domain/governance.py
# and the c4408govvote01 migration).
_VOTE_UNIQUE_INDEX = "uq_votes_proposal_voter_ci"


class GovernanceService:
    """
    On-chain governance system backed by SQLModel persistence.

    Implements:
    - Proposal lifecycle
    - Stake-weighted voting
    - Quorum and threshold checks
    - Proposal execution
    """

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    # ------------------------------------------------------------------
    # SQLModel-based async methods for the governance.py router
    # ------------------------------------------------------------------

    def get_or_create_profile(self, user_id: str, initial_voting_power: float = 0.0) -> Any:
        """Get or create a GovernanceProfile by user_id."""
        from ..domain.governance import GovernanceProfile, GovernanceRole
        from sqlmodel import select as sm_select

        stmt = sm_select(GovernanceProfile).where(GovernanceProfile.user_id == user_id)
        result = self._session_factory.execute(stmt).scalars().first()
        if result:
            return result
        profile = GovernanceProfile(
            user_id=user_id,
            role=GovernanceRole.MEMBER,
            voting_power=initial_voting_power,
        )
        self._session_factory.add(profile)
        self._session_factory.commit()
        self._session_factory.refresh(profile)
        return profile

    def _delegation_frozen(self) -> bool:
        """#2495: True while any *voted* governance, grant, or economic vote is open.

        Votes snapshot ``effective_voting_power`` at cast time, so moving
        stake mid-vote lets the same underlying stake be re-counted by a
        fresh profile on the same contest. Delegation (including
        re-delegation) is therefore refused until no votable contest has an
        open window *and* has already counted stake. #2512: an opened but
        still unvoted contest freezes nothing — otherwise any authenticated
        user could lock delegation globally just by proposing. The
        invariant that matters is preserved: once any stake has been
        snapshotted into an open contest's tally, delegation stays frozen
        until that contest closes, so counted stake cannot move.
        Profiles, tallies, and already-cast votes are untouched — the
        freeze only blocks the move.
        """
        from ..domain.economic_proposal import EconomicParameterProposal, EconomicProposalStatus
        from ..domain.grant import GrantProposal, GrantStatus
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus
        from sqlmodel import col, select as sm_select

        now = _utc_now()

        def _window_open(ends: datetime | None) -> bool:
            if ends is None:
                return True
            if ends.tzinfo is not None:
                ends = ends.replace(tzinfo=None)
            return ends > now

        def _counted_stake(*tallies: float | None) -> bool:
            return sum(float(t or 0.0) for t in tallies) > 0

        gov_open = self._session_factory.execute(
            sm_select(
                DomainProposal.votes_for,
                DomainProposal.votes_against,
                DomainProposal.votes_abstain,
            ).where(
                DomainProposal.status == ProposalStatus.ACTIVE,
                DomainProposal.voting_ends > now,
            )
        ).all()
        if any(_counted_stake(r[0], r[1], r[2]) for r in gov_open):
            return True
        grant_open = (
            self._session_factory.execute(
                sm_select(GrantProposal).where(
                    col(GrantProposal.status).in_(
                        [
                            GrantStatus.VOTING,
                            GrantStatus.SUBMITTED,
                            GrantStatus.UNDER_REVIEW,
                            GrantStatus.ACTIVE,
                        ]
                    )
                )
            )
            .scalars()
            .all()
        )
        if any(
            _window_open(g.voting_ends) and _counted_stake(g.votes_for, g.votes_against, g.votes_abstain) for g in grant_open
        ):
            return True
        econ_open = (
            self._session_factory.execute(
                sm_select(EconomicParameterProposal).where(
                    col(EconomicParameterProposal.status).in_(
                        [EconomicProposalStatus.SUBMITTED, EconomicProposalStatus.ACTIVE]
                    )
                )
            )
            .scalars()
            .all()
        )
        return any(
            _window_open(p.voting_ends) and _counted_stake(p.votes_for, p.votes_against, p.votes_abstain) for p in econ_open
        )

    def delegate_votes(self, delegator_id: str, delegatee_id: str) -> Any:
        """Delegate voting power from delegator to delegatee."""
        from ..domain.governance import GovernanceProfile
        from sqlmodel import select as sm_select

        delegator = (
            self._session_factory.execute(sm_select(GovernanceProfile).where(GovernanceProfile.profile_id == delegator_id))
            .scalars()
            .first()
        )
        if not delegator:
            raise ValueError(f"Profile {delegator_id} not found")
        delegatee = (
            self._session_factory.execute(sm_select(GovernanceProfile).where(GovernanceProfile.profile_id == delegatee_id))
            .scalars()
            .first()
        )
        if not delegatee:
            raise ValueError(f"Profile {delegatee_id} not found")
        power = delegator.voting_power or 0.0
        previous_delegate_to = delegator.delegate_to
        if previous_delegate_to != delegatee_id:
            # #2495/#2512: delegation moves stake between profiles; while a
            # vote that has already counted stake is open that lets one
            # stake be counted once per sock-puppet profile (vote, delegate,
            # the delegatee votes again). Freeze delegation until every
            # voted open contest closes.
            if self._delegation_frozen():
                raise ValueError("delegation is locked while a governance, grant, or economic vote is open")
            if previous_delegate_to:
                previous = (
                    self._session_factory.execute(
                        sm_select(GovernanceProfile).where(GovernanceProfile.profile_id == previous_delegate_to)
                    )
                    .scalars()
                    .first()
                )
                if previous:
                    previous.delegated_power = max(0.0, (previous.delegated_power or 0.0) - power)
            delegatee.delegated_power = (delegatee.delegated_power or 0.0) + power
            delegator.delegate_to = delegatee_id
        self._session_factory.commit()
        self._session_factory.refresh(delegator)
        return delegator

    def set_voting_power(self, profile_id: str, voting_power: float) -> Any:
        """Admin bootstrap: set a profile's own voting power (#2337).

        ``get_or_create_profile`` only applies ``initial_voting_power`` on
        creation — a profile auto-created at 0 (e.g. by an economic-proposal
        vote) could never gain power except via delegation. This is the
        deliberate admin override for that trap; ``delegated_power`` is
        untouched and ``effective_voting_power`` still parks own power while
        ``delegate_to`` is set.
        """
        from ..domain.governance import GovernanceProfile
        from sqlmodel import select as sm_select

        profile = (
            self._session_factory.execute(sm_select(GovernanceProfile).where(GovernanceProfile.profile_id == profile_id))
            .scalars()
            .first()
        )
        if not profile:
            raise ValueError(f"Profile {profile_id} not found")
        profile.voting_power = float(voting_power)
        self._session_factory.add(profile)
        self._session_factory.commit()
        self._session_factory.refresh(profile)
        return profile

    def create_governance_proposal(self, proposer_id: str, proposal_data: dict[str, Any]) -> Any:
        """Create a SQLModel Proposal from a router request dict."""
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus
        from datetime import datetime as _dt

        now = datetime.now(UTC)
        voting_starts = _dt.fromisoformat(proposal_data["voting_starts"]) if proposal_data.get("voting_starts") else now
        voting_ends = (
            _dt.fromisoformat(proposal_data["voting_ends"]) if proposal_data.get("voting_ends") else now + timedelta(days=7)
        )
        proposal = DomainProposal(
            proposer_id=proposer_id,
            title=proposal_data.get("title", ""),
            description=proposal_data.get("description", ""),
            category=proposal_data.get("category", "general"),
            execution_payload=proposal_data.get("execution_payload", {}),
            status=ProposalStatus.ACTIVE,
            quorum_required=proposal_data.get("quorum_required", 1000.0),
            voting_starts=voting_starts,
            voting_ends=voting_ends,
        )
        self._session_factory.add(proposal)
        self._session_factory.commit()
        self._session_factory.refresh(proposal)
        return proposal

    def cast_governance_vote(self, proposal_id: str, voter_id: str, vote_type: Any, reason: str | None = None) -> Any:
        """Cast a vote using SQLModel domain models."""
        from ..domain.governance import (
            GovernanceProfile,
            Proposal as DomainProposal,
            ProposalStatus,
            Vote as DomainVote,
            effective_voting_power,
        )
        from sqlmodel import select as sm_select

        proposal = (
            self._session_factory.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == proposal_id))
            .scalars()
            .first()
        )
        if not proposal:
            raise ValueError(f"Proposal {proposal_id} not found")
        # #2694: votes are only accepted while the proposal is ACTIVE and
        # inside its voting window — the tally lifecycle relies on it.
        if proposal.status != ProposalStatus.ACTIVE:
            raise ValueError(f"Proposal {proposal_id} is not open for voting")
        now = _utc_now()
        voting_starts = proposal.voting_starts
        voting_ends = proposal.voting_ends
        if voting_starts.tzinfo is not None:
            voting_starts = voting_starts.replace(tzinfo=None)
        if voting_ends.tzinfo is not None:
            voting_ends = voting_ends.replace(tzinfo=None)
        if now < voting_starts or now > voting_ends:
            raise ValueError(f"Proposal {proposal_id} is outside its voting window")
        # #2694: voter_id is the JWT sub (a user id) — resolve the governance
        # profile by user_id, then key the vote by profile_id (the FK target).
        voter = (
            self._session_factory.execute(sm_select(GovernanceProfile).where(GovernanceProfile.user_id == voter_id))
            .scalars()
            .first()
        )
        vote_owner_id = voter.profile_id if voter else voter_id
        power = effective_voting_power(voter) if voter else 0.0
        existing = (
            self._session_factory.execute(
                sm_select(DomainVote).where(DomainVote.proposal_id == proposal_id, DomainVote.voter_id == vote_owner_id)
            )
            .scalars()
            .first()
        )
        if existing:
            raise DuplicateVoteError("voter has already voted on this proposal")  # #1071: one vote per voter
        vote = DomainVote(
            proposal_id=proposal_id,
            voter_id=vote_owner_id,
            vote_type=vote_type,
            voting_power_used=power,
            reason=reason,
        )
        from sqlalchemy import update as sa_update
        from sqlalchemy.exc import IntegrityError
        from sqlmodel import col

        self._session_factory.add(vote)
        # #4408 (same fix as apps/governance #3064): bump the proposal tally
        # with a single atomic UPDATE — ``col + :power`` evaluates inside the
        # database, so concurrent voters on separate sessions can no longer
        # interleave a read-modify-write and silently drop each other's
        # increments. synchronize_session=False keeps this a pure
        # single-statement write; the proposal's in-session copy expires at
        # commit and reloads on next access.
        tally_column = {
            "for": "votes_for",
            "against": "votes_against",
        }.get(str(vote_type), "votes_abstain")
        self._session_factory.execute(
            sa_update(DomainProposal)
            .where(col(DomainProposal.proposal_id) == proposal_id)
            .values({tally_column: col(getattr(DomainProposal, tally_column)) + power})
            .execution_options(synchronize_session=False)
        )
        if voter:
            voter.total_votes_cast += 1
            voter.last_voted_at = datetime.now(UTC)
        try:
            self._session_factory.commit()
        except IntegrityError as exc:
            # The duplicate-vote scan above is check-then-insert;
            # _VOTE_UNIQUE_INDEX is the DB backstop for a racer that passed
            # the same scan. Roll back (which also reverts the tally bump)
            # and surface the same duplicate error the sequential path
            # raises. Matching on the index name keeps unrelated integrity
            # failures (FK, PK) visible.
            self._session_factory.rollback()
            if _VOTE_UNIQUE_INDEX in str(exc):
                raise DuplicateVoteError(f"voter {vote_owner_id} has already voted on proposal {proposal_id}") from None
            raise
        self._session_factory.refresh(vote)
        return vote

    def process_proposal_lifecycle(self, proposal_id: str) -> Any:
        """Check and update proposal status based on voting results."""
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus
        from sqlmodel import select as sm_select

        proposal = (
            self._session_factory.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == proposal_id))
            .scalars()
            .first()
        )
        if not proposal:
            raise ValueError(f"Proposal {proposal_id} not found")
        if proposal.status != ProposalStatus.ACTIVE:
            return proposal
        voting_ends = proposal.voting_ends
        if voting_ends.tzinfo is not None:
            voting_ends = voting_ends.replace(tzinfo=None)
        if _utc_now() < voting_ends:
            return proposal
        total = proposal.votes_for + proposal.votes_against + proposal.votes_abstain
        if total < proposal.quorum_required:
            proposal.status = ProposalStatus.DEFEATED
        elif proposal.votes_for > proposal.votes_against:
            proposal.status = ProposalStatus.SUCCEEDED
        else:
            proposal.status = ProposalStatus.DEFEATED
        self._session_factory.commit()
        self._session_factory.refresh(proposal)
        return proposal

    def execute_governance_proposal(self, proposal_id: str, executor_id: str) -> Any:
        """Execute a succeeded proposal."""
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus
        from sqlmodel import select as sm_select

        proposal = (
            self._session_factory.execute(sm_select(DomainProposal).where(DomainProposal.proposal_id == proposal_id))
            .scalars()
            .first()
        )
        if not proposal:
            raise ValueError(f"Proposal {proposal_id} not found")
        if proposal.status != ProposalStatus.SUCCEEDED:
            raise ValueError(f"Cannot execute proposal with status: {proposal.status}")
        proposal.status = ProposalStatus.EXECUTED
        proposal.executed_at = datetime.now(UTC)
        self._session_factory.commit()
        self._session_factory.refresh(proposal)
        return proposal

    def generate_transparency_report(self, period: str) -> Any:
        """Generate a transparency report for a given period."""
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus, TransparencyReport, Vote as DomainVote
        from sqlalchemy import func
        from sqlmodel import col, select as sm_select

        # Aggregate in SQL (#3840 MEM-COORD-SQL-ALL-1): the report only needs
        # counts/sums, not the proposal and vote rows themselves.
        total_proposals = self._session_factory.execute(
            sm_select(func.count(DomainProposal.proposal_id)).select_from(DomainProposal)  # type: ignore[arg-type]
        ).scalar_one()
        passed_proposals = self._session_factory.execute(
            sm_select(func.count(DomainProposal.proposal_id))  # type: ignore[arg-type]
            .select_from(DomainProposal)
            .where(col(DomainProposal.status).in_([ProposalStatus.SUCCEEDED, ProposalStatus.EXECUTED]))
        ).scalar_one()
        active_voters = self._session_factory.execute(
            sm_select(func.count(func.distinct(DomainVote.voter_id))).select_from(DomainVote)
        ).scalar_one()
        total_voting_power = self._session_factory.execute(
            sm_select(func.coalesce(func.sum(DomainVote.voting_power_used), 0)).select_from(DomainVote)
        ).scalar_one()
        report = TransparencyReport(
            period=period,
            total_proposals=total_proposals,
            passed_proposals=passed_proposals,
            active_voters=active_voters,
            total_voting_power_participated=float(total_voting_power),
            treasury_inflow=0.0,
            treasury_outflow=0.0,
        )
        self._session_factory.add(report)
        self._session_factory.commit()
        self._session_factory.refresh(report)
        return report

    # ------------------------------------------------------------------
    # Enhanced governance methods (in-memory, return dicts)
    # ------------------------------------------------------------------

    def create_regional_council(
        self,
        region: str,
        council_name: str,
        jurisdiction: str,
        council_members: list[str],
        budget_allocation: Decimal,
    ) -> dict[str, Any]:
        from ..domain.governance import RegionalCouncil

        council = RegionalCouncil(
            region=region,
            council_name=council_name,
            jurisdiction=jurisdiction,
            members=council_members,
            budget_allocation=Decimal(str(budget_allocation)),
        )
        self._session_factory.add(council)
        self._session_factory.commit()
        self._session_factory.refresh(council)
        return {
            "council_id": council.council_id,
            "region": council.region,
            "council_name": council.council_name,
            "jurisdiction": council.jurisdiction,
            "members": council.members,
            "budget_allocation": str(council.budget_allocation),
            "created_at": council.created_at.isoformat(),
        }

    def get_regional_councils(self, region: str | None = None) -> list[dict[str, Any]]:
        from ..domain.governance import RegionalCouncil
        from sqlmodel import select as sm_select

        stmt = sm_select(RegionalCouncil)
        if region:
            stmt = stmt.where(RegionalCouncil.region == region)
        rows = self._session_factory.execute(stmt).scalars().all()
        return [
            {
                "council_id": c.council_id,
                "region": c.region,
                "council_name": c.council_name,
                "jurisdiction": c.jurisdiction,
                "members": c.members,
                "budget_allocation": str(c.budget_allocation),
                "created_at": c.created_at.isoformat(),
            }
            for c in rows
        ]

    def create_regional_proposal(
        self,
        council_id: str,
        title: str,
        description: str,
        proposal_type: str,
        amount_requested: Decimal,
        proposer_address: str,
    ) -> dict[str, Any]:
        from ..domain.governance import Proposal as DomainProposal, ProposalStatus, RegionalCouncil
        from sqlmodel import select as sm_select

        council = self._session_factory.execute(
            sm_select(RegionalCouncil).where(RegionalCouncil.council_id == council_id)
        ).scalar_one_or_none()
        if not council:
            raise ValueError(f"Council {council_id} not found")
        proposer = self.get_or_create_profile(proposer_address)
        proposal_id = f"rprop_{uuid4().hex[:8]}"
        now = datetime.now(UTC)
        proposal = DomainProposal(
            proposal_id=proposal_id,
            proposer_id=proposer.profile_id,
            council_id=council_id,
            title=title,
            description=description,
            category=proposal_type,
            execution_payload={"amount_requested": str(amount_requested)},
            status=ProposalStatus.ACTIVE,
            voting_starts=now,
            voting_ends=now + timedelta(days=7),
        )
        self._session_factory.add(proposal)
        self._session_factory.commit()
        self._session_factory.refresh(proposal)
        return {
            "proposal_id": proposal.proposal_id,
            "council_id": proposal.council_id,
            "title": proposal.title,
            "description": proposal.description,
            "proposal_type": proposal.category,
            "amount_requested": str(amount_requested),
            "proposer_address": proposer_address,
            "status": proposal.status.value,
            "created_at": proposal.created_at.isoformat(),
        }

    def vote_on_regional_proposal(self, proposal_id: str, voter_address: str, vote_type: Any) -> dict[str, Any]:
        """Cast a vote on a regional proposal.

        #1847: voting power is derived from the voter's stored profile
        (own + delegated) — never from the request — and one vote per
        voter per proposal is enforced, matching cast_governance_vote.
        """
        from ..domain.governance import (
            Proposal as DomainProposal,
            ProposalStatus,
            Vote as DomainVote,
            effective_voting_power,
        )
        from sqlmodel import select as sm_select

        proposal = self._session_factory.execute(
            sm_select(DomainProposal).where(DomainProposal.proposal_id == proposal_id)
        ).scalar_one_or_none()
        if not proposal:
            raise ValueError(f"Proposal {proposal_id} not found")
        if proposal.status != ProposalStatus.ACTIVE:
            raise ValueError(f"Proposal is not active: {proposal.status.value}")
        # #5129: the window check cast_governance_vote already had — a vote
        # after voting_ends (or before voting_starts) is outside the window
        # whatever the status says; without it the vote was accepted and
        # counted until something else moved the status off active.
        now = _utc_now()
        voting_starts = proposal.voting_starts
        voting_ends = proposal.voting_ends
        if voting_starts is not None and voting_starts.tzinfo is not None:
            voting_starts = voting_starts.replace(tzinfo=None)
        if voting_ends is not None and voting_ends.tzinfo is not None:
            voting_ends = voting_ends.replace(tzinfo=None)
        if (voting_starts is not None and now < voting_starts) or (voting_ends is not None and now > voting_ends):
            raise ValueError(f"Proposal {proposal_id} is outside its voting window")
        voter = self.get_or_create_profile(voter_address)
        existing = self._session_factory.execute(
            sm_select(DomainVote).where(DomainVote.proposal_id == proposal_id, DomainVote.voter_id == voter.profile_id)
        ).scalar_one_or_none()
        if existing:
            raise DuplicateVoteError("voter has already voted on this proposal")
        voting_power = effective_voting_power(voter)
        vote = DomainVote(
            proposal_id=proposal_id,
            voter_id=voter.profile_id,
            vote_type=vote_type,
            voting_power_used=voting_power,
        )
        from sqlalchemy import update as sa_update
        from sqlalchemy.exc import IntegrityError
        from sqlmodel import col

        self._session_factory.add(vote)
        # #4408: same atomic tally + unique-index backstop as
        # cast_governance_vote — this method writes the same votes table.
        tally_column = {
            "for": "votes_for",
            "against": "votes_against",
        }.get(str(vote_type), "votes_abstain")
        self._session_factory.execute(
            sa_update(DomainProposal)
            .where(col(DomainProposal.proposal_id) == proposal_id)
            .values({tally_column: col(getattr(DomainProposal, tally_column)) + voting_power})
            .execution_options(synchronize_session=False)
        )
        try:
            self._session_factory.commit()
        except IntegrityError as exc:
            self._session_factory.rollback()
            if _VOTE_UNIQUE_INDEX in str(exc):
                raise DuplicateVoteError(f"voter {voter.profile_id} has already voted on proposal {proposal_id}") from None
            raise
        self._session_factory.refresh(vote)
        return {
            "proposal_id": proposal_id,
            "voter_address": voter_address,
            "vote_type": str(vote_type),
            "voting_power": voting_power,
            "timestamp": vote.created_at.isoformat(),
        }

    # Treasury and staking read/write methods were removed in #2170: they
    # returned fabricated data (zero balances, empty lists, a hardcoded 5%
    # APY) with no on-chain backing. The corresponding router endpoints are
    # honest 501 stubs; re-add real implementations backed by chain state.

    def get_governance_analytics(self, time_period_days: int = 30) -> dict[str, Any]:
        from ..domain.governance import (
            GovernanceProfile,
            Proposal as DomainProposal,
            ProposalStatus,
            RegionalCouncil,
            Vote as DomainVote,
        )
        from sqlmodel import func, select as sm_select

        total = self._session_factory.execute(sm_select(func.count(DomainProposal.proposal_id))).scalar() or 0  # type: ignore[arg-type]
        active = (
            self._session_factory.execute(
                sm_select(func.count(DomainProposal.proposal_id)).where(DomainProposal.status == ProposalStatus.ACTIVE)  # type: ignore[arg-type]
            ).scalar()
            or 0
        )
        passed = (
            self._session_factory.execute(
                sm_select(func.count(DomainProposal.proposal_id)).where(DomainProposal.status == ProposalStatus.SUCCEEDED)  # type: ignore[arg-type]
            ).scalar()
            or 0
        )
        total_votes = self._session_factory.execute(sm_select(func.count(DomainVote.vote_id))).scalar() or 0  # type: ignore[arg-type]
        total_councils = self._session_factory.execute(sm_select(func.count(RegionalCouncil.council_id))).scalar() or 0  # type: ignore[arg-type]
        council_regions = self._session_factory.execute(sm_select(RegionalCouncil.region).distinct()).scalars().all()
        total_profiles = self._session_factory.execute(sm_select(func.count(GovernanceProfile.profile_id))).scalar() or 0  # type: ignore[arg-type]
        distinct_voters = (
            self._session_factory.execute(sm_select(func.count(func.distinct(DomainVote.voter_id)))).scalar() or 0
        )
        participation_rate = round(distinct_voters / total_profiles * 100, 2) if total_profiles else 0.0
        return {
            "time_period_days": time_period_days,
            "proposals": {
                "total": total,
                "still_active": active,
                "passed": passed,
                "total_votes": total_votes,
                "participation_rate": participation_rate,
            },
            "regional_councils": {"total_councils": total_councils, "regions": len(council_regions)},
            # No on-chain treasury exists — these are placeholders, not a
            # live balance. Marked so consumers do not read them as real.
            "treasury": {
                "total_allocations": 0.0,
                "total_balance": 0.0,
                "simulated": True,
            },  # not-money: ratio, threshold or configuration default — not an amount of money
            # No on-chain staking pools exist — same placeholder treatment.
            "staking": {"active_pools": 0, "total_staked": 0.0, "simulated": True},
        }
