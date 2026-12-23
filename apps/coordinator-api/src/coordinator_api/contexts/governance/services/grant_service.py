"""Grant proposal service."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal


from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col

from ..domain.grant import GrantMilestone, GrantProposal, GrantStatus, GrantVote, MilestoneStatus
from coordinator_api.config import settings

logger = logging.getLogger(__name__)


def _to_decimal(value: Decimal | str | float | int | None) -> Decimal:
    """Normalize a monetary value to Decimal."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def _utc_now() -> datetime:
    """Return a naive UTC timestamp (SQLite-friendly)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _as_naive(value: datetime | None) -> datetime | None:
    """Strip timezone info from a stored timestamp for comparisons."""
    if value is None:
        return None
    return value.replace(tzinfo=None) if value.tzinfo else value


# #2356: statuses that still accept votes / can resolve. VOTING is the
# status new proposals open in; SUBMITTED/UNDER_REVIEW remain for rows
# created before the split.
_VOTABLE_STATUSES = frozenset({GrantStatus.VOTING, GrantStatus.SUBMITTED, GrantStatus.UNDER_REVIEW, GrantStatus.ACTIVE})
_RESOLVABLE_STATUSES = frozenset({GrantStatus.VOTING, GrantStatus.SUBMITTED, GrantStatus.UNDER_REVIEW})
_PROCESSABLE_STATUSES = frozenset({GrantStatus.VOTING, GrantStatus.SUBMITTED, GrantStatus.UNDER_REVIEW})

# #4213: milestone states an admin review may approve for disbursement.
# PENDING covers milestones never touched; IN_PROGRESS/SUBMITTED cover the
# applicant-workflow states. Terminal/payout states are excluded so approval
# can never resurrect a paid or in-flight milestone.
_APPROVABLE_MILESTONE_STATUSES = frozenset({MilestoneStatus.PENDING, MilestoneStatus.IN_PROGRESS, MilestoneStatus.SUBMITTED})


def _check_disburse_balance(grant: GrantProposal, disburse_amount: Decimal) -> None:
    """#1071: a disbursement can never exceed what the vote approved."""
    # #1838: non-positive amounts used to pass — a negative disburse
    # DECREASED disbursed_amount (growing headroom for later payouts) and a
    # zero disburse stamped executed_at / flipped ACTIVE for free.
    if disburse_amount <= 0:
        raise ValueError("disbursement amount must be positive")
    if grant.approved_amount - grant.disbursed_amount < disburse_amount:
        raise ValueError("disbursement exceeds the approved balance")


class GrantService:
    """CRUD, voting, and disbursement logic for DAO grants."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create_grant(
        self,
        developer_id: str,
        title: str,
        description: str,
        requested_amount: Decimal | str | float,
        voting_days: int = 7,
    ) -> GrantProposal:
        """Create a new grant proposal."""
        now = _utc_now()
        grant = GrantProposal(
            developer_id=developer_id,
            title=title,
            description=description,
            requested_amount=_to_decimal(requested_amount),
            # #2356: a fresh proposal is in its voting window — SUBMITTED was
            # indistinguishable from "awaiting review" and `--status voting`
            # could never match anything.
            status=GrantStatus.VOTING,
            voting_starts=now,
            voting_ends=now + timedelta(days=voting_days),
            # #5057: the resolution check (`total < grant.quorum`) was vacuous
            # because nothing ever set the field — a grant could pass on the
            # applicant's self-vote alone.
            quorum=settings.grant_quorum,
        )
        self.session.add(grant)
        self.session.commit()
        self.session.refresh(grant)
        return grant

    def get_grant(self, grant_id: str) -> GrantProposal | None:
        """Get a grant by ID."""
        return self.session.get(GrantProposal, grant_id)

    def list_grants(
        self,
        developer_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[GrantProposal]:
        """List grant proposals with optional filters."""
        stmt = select(GrantProposal)
        if developer_id:
            stmt = stmt.where(GrantProposal.developer_id == developer_id)  # type: ignore[arg-type]
        if status:
            stmt = stmt.where(GrantProposal.status == status)  # type: ignore[arg-type]
        stmt = stmt.order_by(GrantProposal.created_at.desc()).limit(limit).offset(offset)  # type: ignore[attr-defined]
        return list(self.session.execute(stmt).scalars().all())

    def create_milestone(
        self,
        grant_id: str,
        title: str,
        description: str,
        amount: Decimal | str | float,
        due_date: datetime | None = None,
        *,
        caller_sub: str | None = None,
        caller_role: str | None = None,
    ) -> GrantMilestone:
        """Add a milestone to a grant.

        Only the grant applicant or an admin may add milestones (#5058) —
        pre-fix any client could attach arbitrary milestones (incl. zero or
        negative amounts) to another applicant's grant."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise ValueError("Grant not found")
        if caller_role != "admin" and grant.developer_id != caller_sub:
            raise PermissionError("Only the grant applicant or an admin can add milestones")
        if _to_decimal(amount) <= 0:
            raise ValueError("Milestone amount must be above zero")
        milestone = GrantMilestone(
            grant_id=grant_id,
            title=title,
            description=description,
            amount=_to_decimal(amount),
            due_date=due_date,
        )
        self.session.add(milestone)
        self.session.commit()
        self.session.refresh(milestone)
        return milestone

    def approve_milestone(self, grant_id: str, milestone_id: str) -> GrantMilestone:
        """Approve a milestone for disbursement (#4213).

        ``claim_milestone_for_payout`` requires APPROVED but nothing could
        reach it — milestones are created PENDING. The transition is a CAS
        UPDATE so a concurrent approve/disburse cannot double-claim; the
        grant's own APPROVED/ACTIVE gate still applies at payout time."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if milestone is None or milestone.grant_id != grant_id:
            raise ValueError("Milestone not found")
        now = _utc_now()
        claim = self.session.execute(
            update(GrantMilestone)
            .where(
                col(GrantMilestone.id) == milestone_id,
                col(GrantMilestone.status).in_(_APPROVABLE_MILESTONE_STATUSES),
            )
            .values(status=MilestoneStatus.APPROVED, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            self.session.rollback()
            fresh = self.session.get(GrantMilestone, milestone_id)
            if fresh is not None and fresh.status in {MilestoneStatus.DISBURSING, MilestoneStatus.PAID}:
                raise ValueError("Milestone is already paid or disbursing")
            raise ValueError("Milestone is not in an approvable state")
        self.session.commit()
        self.session.refresh(milestone)
        return milestone

    def get_milestones(self, grant_id: str) -> list[GrantMilestone]:
        """Get all milestones for a grant."""
        stmt = (
            select(GrantMilestone)
            .where(GrantMilestone.grant_id == grant_id)  # type: ignore[arg-type]
            .order_by(GrantMilestone.created_at)  # type: ignore[arg-type]
        )
        return list(self.session.execute(stmt).scalars().all())

    def _check_vote_eligibility(self, grant: GrantProposal, voter_id: str | None) -> None:
        """The voter-eligibility gauntlet for `vote` — raises on any refusal."""
        if grant.status not in _VOTABLE_STATUSES:
            raise ValueError("Grant is not open for voting")
        if voter_id is not None and voter_id == grant.developer_id:
            # #5057: the applicant may not vote on their own proposal —
            # combined with a zero quorum pre-fix, one self-vote decided grants.
            raise PermissionError("The grant applicant may not vote on their own proposal")
        if voter_id is not None:
            # #5056: one-vote-per-voter is now database-enforced. The metadata
            # list is only read, never written: it remains the record of votes
            # cast before the constraint existed, so a voter in it must still be
            # refused, but new votes live in grant_vote rows whose unique
            # (grant, voter) constraint is checked by the database inside this
            # transaction — parallel votes cannot both pass the way both copies
            # of the in-memory metadata check once did.
            legacy_voters = set((grant.proposal_metadata or {}).get("voters") or [])
            if voter_id in legacy_voters:
                raise ValueError("voter has already voted on this grant")

    def vote(self, grant_id: str, vote: str, voting_power: float, voter_id: str | None = None) -> GrantProposal:
        """Cast a vote on a grant and resolve if voting has ended."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise ValueError("Grant not found")
        self._check_vote_eligibility(grant, voter_id)
        now = _utc_now()
        voting_ends = _as_naive(grant.voting_ends)
        if voting_ends and now > voting_ends:
            raise ValueError("Voting period has ended")
        counter = {"for": "votes_for", "against": "votes_against", "abstain": "votes_abstain"}.get(vote)
        if counter is None:
            raise ValueError("Invalid vote type")
        if voter_id is not None:
            # #5056: the vote row goes in before the counter increment, in the
            # same transaction. A concurrent same-voter vote fails this insert
            # with the unique constraint — and because nothing has committed,
            # its counter increment rolls back with it: the loser neither
            # counts nor half-records. IntegrityError becomes the same
            # ValueError the metadata check used to raise, keeping the
            # router's 400 contract.
            self.session.add(GrantVote(grant_id=grant_id, voter_id=voter_id, vote=vote, voting_power=voting_power))
            try:
                self.session.flush()
            except IntegrityError:
                self.session.rollback()
                raise ValueError("voter has already voted on this grant") from None
        else:
            self.session.flush()
        # #1798: atomic increment — votes_for/against/abstain are SQL-side
        # `col = col + power`, so concurrent votes cannot lose each other's
        # counts. The status predicate is the CAS: a grant that resolved
        # (or was cancelled) between the read and this write takes rowcount 0.
        claim = self.session.execute(
            update(GrantProposal)
            .where(
                col(GrantProposal.id) == grant_id,
                col(GrantProposal.status).in_(_VOTABLE_STATUSES),
            )
            .values(**{counter: getattr(GrantProposal, counter) + voting_power})
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            self.session.rollback()
            raise ValueError("Grant is not open for voting")
        self.session.refresh(grant)
        self._check_resolution(grant, now)
        self.session.add(grant)
        self.session.commit()
        self.session.refresh(grant)
        return grant

    def process_grant(self, grant_id: str) -> GrantProposal:
        """Resolve a grant proposal after voting ends."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise ValueError("Grant not found")
        # #1838: ACTIVE grants are already resolved and disbursing — letting
        # process_grant re-resolve them regressed ACTIVE->APPROVED and
        # rewrote approved_amount.
        if grant.status not in _PROCESSABLE_STATUSES:
            raise ValueError("Grant is not in a processable state")
        self._check_resolution(grant, _utc_now())
        self.session.add(grant)
        self.session.commit()
        self.session.refresh(grant)
        return grant

    def _check_resolution(self, grant: GrantProposal, now: datetime) -> None:
        """Resolve the grant outcome once voting ends."""
        voting_ends = _as_naive(grant.voting_ends)
        if voting_ends and now < voting_ends:
            return
        total = grant.votes_for + grant.votes_against + grant.votes_abstain
        if total < grant.quorum:
            return
        for_against = grant.votes_for + grant.votes_against
        if for_against == 0:
            return
        if grant.votes_for / for_against >= grant.passing_threshold:
            # #1838: only an unresolved grant may transition — an APPROVED or
            # ACTIVE grant re-resolved here used to regress to APPROVED with
            # approved_amount rewritten to requested_amount (or flip to
            # REJECTED if votes shifted).
            if grant.status in _RESOLVABLE_STATUSES:
                grant.status = GrantStatus.APPROVED
                grant.approved_amount = grant.requested_amount
        elif grant.status in _RESOLVABLE_STATUSES:
            grant.status = GrantStatus.REJECTED

    def disburse(
        self,
        grant_id: str,
        milestone_id: str | None = None,
        amount: Decimal | str | float | None = None,
    ) -> GrantProposal:
        """Disburse funds for a grant or a specific milestone.

        #2677: accounting only — this moves DB counters, no AIT leaves a
        treasury account. The HTTP route refuses with 501 until a real
        payout path is wired; do not treat COMPLETED/disbursed_amount as
        evidence funds moved."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise ValueError("Grant not found")
        if grant.status not in {GrantStatus.APPROVED, GrantStatus.ACTIVE}:
            raise ValueError("Grant is not approved")
        if milestone_id:
            disburse_amount = self._claim_milestone_for_disburse(grant, milestone_id, amount)
        else:
            if amount is None:
                raise ValueError("Amount required when no milestone is specified")
            disburse_amount = _to_decimal(amount)
            _check_disburse_balance(grant, disburse_amount)
        self._cas_grant_disburse(grant_id, disburse_amount)
        self.session.commit()
        self.session.refresh(grant)
        return grant

    def _claim_milestone_for_disburse(
        self,
        grant: GrantProposal,
        milestone_id: str,
        amount: Decimal | str | float | None,
    ) -> Decimal:
        """Validate and atomically claim a milestone for disbursement (#1798).

        Returns the amount to disburse. The PAID claim is a conditional
        UPDATE — two concurrent disburses of the same milestone cannot both
        mark it paid."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if not milestone or milestone.grant_id != grant.id:
            raise ValueError("Milestone not found")
        if milestone.status == MilestoneStatus.PAID:
            raise ValueError("Milestone already paid")
        if milestone.status != MilestoneStatus.APPROVED:
            raise ValueError("Milestone is not approved for disbursement")
        # #1838: the milestone's approved amount is authoritative — a
        # caller-supplied override let one small milestone drain the whole
        # grant in a single call.
        if amount is not None and _to_decimal(amount) != milestone.amount:
            raise ValueError("milestone disbursement amount is fixed by the milestone")
        disburse_amount = milestone.amount
        _check_disburse_balance(grant, disburse_amount)
        now = _utc_now()
        claim = self.session.execute(
            update(GrantMilestone)
            .where(
                col(GrantMilestone.id) == milestone_id,
                col(GrantMilestone.status) == MilestoneStatus.APPROVED,
            )
            .values(status=MilestoneStatus.PAID, completed_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            self.session.rollback()
            fresh = self.session.get(GrantMilestone, milestone_id)
            if fresh is not None and fresh.status == MilestoneStatus.PAID:
                raise ValueError("Milestone already paid")
            raise ValueError("Milestone is not approved for disbursement")
        return disburse_amount

    def _cas_grant_disburse(self, grant_id: str, disburse_amount: Decimal) -> None:
        """CAS the payout onto the grant row (#1798).

        The remaining-balance predicate lives in WHERE, so a concurrent
        disburse that already consumed the headroom makes rowcount 0 instead
        of silently overdrawing approved_amount. The status CASE keeps
        COMPLETED/ACTIVE truthful without a second read."""
        now = _utc_now()
        claim = self.session.execute(
            update(GrantProposal)
            .where(
                col(GrantProposal.id) == grant_id,
                col(GrantProposal.status).in_([GrantStatus.APPROVED, GrantStatus.ACTIVE]),
                col(GrantProposal.approved_amount) - col(GrantProposal.disbursed_amount) >= disburse_amount,
            )
            .values(
                disbursed_amount=col(GrantProposal.disbursed_amount) + disburse_amount,
                status=case(
                    (
                        col(GrantProposal.disbursed_amount) + disburse_amount >= col(GrantProposal.approved_amount),
                        GrantStatus.COMPLETED.name,
                    ),
                    else_=GrantStatus.ACTIVE.name,
                ),
                executed_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            self.session.rollback()
            fresh_grant = self.session.get(GrantProposal, grant_id)
            if fresh_grant is not None and fresh_grant.status not in {GrantStatus.APPROVED, GrantStatus.ACTIVE}:
                raise ValueError("Grant is not approved")
            raise ValueError("disbursement exceeds the approved balance")

    # ------------------------------------------------------------------
    # #4171: on-chain payout path. The HTTP route reserves the milestone
    # (APPROVED -> DISBURSING) plus grant headroom, submits the treasury
    # TRANSFER, and only then marks PAID — see grant_payout.py.
    # ------------------------------------------------------------------

    def claim_milestone_for_payout(self, grant_id: str, milestone_id: str) -> tuple[GrantProposal, GrantMilestone]:
        """Atomically reserve a milestone for on-chain disbursement.

        One transaction flips the milestone APPROVED -> DISBURSING and
        reserves ``milestone.amount`` of the grant's approved headroom in
        ``payout_reserved_amount`` — committed *before* the chain submit so
        a crash cannot leave an unpayable reservation or allow a second
        disburse to spend the same headroom. Returns (grant, milestone)."""
        grant, milestone, amount = self._validate_milestone_for_payout(grant_id, milestone_id)
        now = _utc_now()
        milestone_claim = self.session.execute(
            update(GrantMilestone)
            .where(
                col(GrantMilestone.id) == milestone_id,
                col(GrantMilestone.status) == MilestoneStatus.APPROVED,
            )
            .values(status=MilestoneStatus.DISBURSING, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(milestone_claim, "rowcount", 0) != 1:
            self.session.rollback()
            raise ValueError("Milestone is not approved for disbursement")
        reserve = self.session.execute(
            update(GrantProposal)
            .where(
                col(GrantProposal.id) == grant_id,
                col(GrantProposal.status).in_([GrantStatus.APPROVED, GrantStatus.ACTIVE]),
                col(GrantProposal.approved_amount)
                - col(GrantProposal.disbursed_amount)
                - col(GrantProposal.payout_reserved_amount)
                >= amount,
            )
            .values(payout_reserved_amount=col(GrantProposal.payout_reserved_amount) + amount, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(reserve, "rowcount", 0) != 1:
            self.session.rollback()
            raise ValueError("disbursement exceeds the approved balance")
        self.session.commit()
        self.session.refresh(grant)
        self.session.refresh(milestone)
        return grant, milestone

    def _validate_milestone_for_payout(
        self, grant_id: str, milestone_id: str
    ) -> tuple[GrantProposal, GrantMilestone, Decimal]:
        """Read-side checks for the payout reservation; the CAS UPDATEs in
        ``claim_milestone_for_payout`` remain the atomic guard."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise ValueError("Grant not found")
        if grant.status not in {GrantStatus.APPROVED, GrantStatus.ACTIVE}:
            raise ValueError("Grant is not approved")
        milestone = self.session.get(GrantMilestone, milestone_id)
        if not milestone or milestone.grant_id != grant.id:
            raise ValueError("Milestone not found")
        if milestone.status == MilestoneStatus.PAID:
            raise ValueError("Milestone already paid")
        if milestone.status == MilestoneStatus.DISBURSING:
            raise ValueError("Milestone disbursement already in flight")
        if milestone.status != MilestoneStatus.APPROVED:
            raise ValueError("Milestone is not approved for disbursement")
        amount = milestone.amount
        if amount <= 0:
            raise ValueError("disbursement amount must be positive")
        headroom = grant.approved_amount - grant.disbursed_amount - grant.payout_reserved_amount
        if headroom < amount:
            raise ValueError("disbursement exceeds the approved balance")
        return grant, milestone, amount

    def complete_milestone_disburse(
        self,
        grant_id: str,
        milestone_id: str,
        *,
        tx_hash: str,
        payout: dict,
    ) -> GrantProposal:
        """Mark a sealed payout PAID and move the grant counters.

        Runs only after ``wait_for_seal`` confirmed the transfer. The
        milestone's ``evidence.disbursement`` records the tx hash, treasury,
        recipient and unit amount; the grant CAS converts the reservation
        into ``disbursed_amount``. If the grant row can no longer take the
        CAS (e.g. cancelled mid-flight) the milestone still flips PAID —
        the money moved — and the reserved headroom is released with a
        loud log for operator reconciliation."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if milestone is None or milestone.status != MilestoneStatus.DISBURSING:
            raise ValueError("Milestone is not awaiting disbursement")
        now = _utc_now()
        evidence = dict(milestone.evidence) if isinstance(milestone.evidence, dict) else {}
        evidence["disbursement"] = {**payout, "tx_hash": tx_hash, "sealed_at": now.isoformat()}
        milestone.status = MilestoneStatus.PAID
        milestone.completed_at = now
        milestone.evidence = evidence
        milestone.updated_at = now
        amount = milestone.amount
        self.session.add(milestone)
        claim = self.session.execute(
            update(GrantProposal)
            .where(
                col(GrantProposal.id) == grant_id,
                col(GrantProposal.status).in_([GrantStatus.APPROVED, GrantStatus.ACTIVE]),
                col(GrantProposal.approved_amount) - col(GrantProposal.disbursed_amount) >= amount,
            )
            .values(
                disbursed_amount=col(GrantProposal.disbursed_amount) + amount,
                payout_reserved_amount=col(GrantProposal.payout_reserved_amount) - amount,
                status=case(
                    (
                        col(GrantProposal.disbursed_amount) + amount >= col(GrantProposal.approved_amount),
                        GrantStatus.COMPLETED.name,
                    ),
                    else_=GrantStatus.ACTIVE.name,
                ),
                executed_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            # Money moved on-chain; the milestone PAID flip is the truthful
            # record. Release the reservation headroom unconditionally and
            # leave disbursed_amount untouched for operator reconciliation.
            logger.error(
                "Grant %s payout %s sealed but grant CAS failed; releasing reservation for reconciliation",
                grant_id,
                tx_hash,
            )
            self.session.execute(
                update(GrantProposal)
                .where(col(GrantProposal.id) == grant_id)
                .values(
                    payout_reserved_amount=col(GrantProposal.payout_reserved_amount) - amount,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
        self.session.commit()
        grant = self.session.get(GrantProposal, grant_id)
        if grant is None:
            raise ValueError("Grant not found")
        # #4990: the CAS UPDATEs above ran with synchronize_session=False and
        # the request session has expire_on_commit=False, so session.get()
        # returns the identity-map object loaded before the disburse —
        # reporting pre-disburse status/disbursed_amount (observed live on
        # S67: response said approved/0 while the chain had completed/0.5).
        self.session.refresh(grant)
        return grant

    def record_milestone_payout_attempt(self, milestone_id: str, *, payout: dict) -> None:
        """Record the payout intent on a DISBURSING milestone *before* the chain
        submit (#5055). A crash between the submit and the response-time hash
        recording used to leave the reservation with empty evidence — nothing to
        reconcile against. With the intent durable first, the DISBURSING
        reconciler always knows the recipient and amount to look for; the hash,
        when the submit returns one, is merged in later."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if milestone is None or milestone.status != MilestoneStatus.DISBURSING:
            raise ValueError("Milestone is not awaiting disbursement")
        evidence = dict(milestone.evidence) if isinstance(milestone.evidence, dict) else {}
        evidence["disbursement"] = {**payout, "state": "submitting"}
        milestone.evidence = evidence
        milestone.updated_at = _utc_now()
        self.session.add(milestone)
        self.session.commit()

    def record_milestone_payout_pending(self, milestone_id: str, *, tx_hash: str, payout: dict) -> None:
        """Record a submitted-but-unsealed transfer on a DISBURSING milestone.

        The reservation (milestone state + grant headroom) stays — the tx may
        still seal, and releasing it would let a retry double-pay. The hash
        in ``evidence.disbursement`` is what reconciliation checks on-chain."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if milestone is None or milestone.status != MilestoneStatus.DISBURSING:
            raise ValueError("Milestone is not awaiting disbursement")
        evidence = dict(milestone.evidence) if isinstance(milestone.evidence, dict) else {}
        evidence["disbursement"] = {**payout, "tx_hash": tx_hash, "state": "submitted"}
        milestone.evidence = evidence
        milestone.updated_at = _utc_now()
        self.session.add(milestone)
        self.session.commit()

    def release_milestone_payout(self, grant_id: str, milestone_id: str) -> None:
        """Release a DISBURSING reservation back to APPROVED — only called
        when the submit leg provably never reached the chain (no tx hash)."""
        milestone = self.session.get(GrantMilestone, milestone_id)
        if milestone is not None and milestone.status == MilestoneStatus.DISBURSING:
            milestone.status = MilestoneStatus.APPROVED
            milestone.updated_at = _utc_now()
            self.session.add(milestone)
            self.session.execute(
                update(GrantProposal)
                .where(col(GrantProposal.id) == grant_id)
                .values(
                    payout_reserved_amount=col(GrantProposal.payout_reserved_amount) - milestone.amount,
                    updated_at=_utc_now(),
                )
                .execution_options(synchronize_session=False)
            )
            self.session.commit()
