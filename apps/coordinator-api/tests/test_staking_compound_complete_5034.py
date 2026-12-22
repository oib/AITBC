"""Pin tests for #5034 — the DB stake amount must never exceed the
on-chain lock, and complete must report the release actually requested.

Pre-fix: (1) the auto-compound branch of _calculate_rewards folded
accrued rewards into `amount` with no additional chain lock, so the
STAKE_RELEASE at completion (release_amount=stake.amount) asked the
chain for more than the lock holds; (2) complete_unbonding reported a
10% early-completion penalty deducted from the reported total — but the
chain release was always the full amount, so the penalty was fiction.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlmodel import Session

from coordinator_api.contexts.staking.domain.staking import AgentMetrics, AgentStake, PerformanceTier
from coordinator_api.contexts.staking.services.staking_service import StakingService

AGENT = "0x" + "cc" * 20
STAKER = "0x" + "dd" * 20


def _agent(session: Session) -> None:
    session.add(AgentMetrics(agent_wallet=AGENT, total_staked=Decimal("0"), current_tier=PerformanceTier.BRONZE))
    session.commit()


def _stake(session: Session, amount: str = "200", *, compound: bool) -> AgentStake:
    return StakingService(session).create_stake(STAKER, AGENT, Decimal(amount), lock_period=30, auto_compound=compound)


def _backdate_rewards(session: Session, stake_id: str, days: int = 3650) -> None:
    """Force a large reward accrual at the next _calculate_rewards pass."""
    stake = session.get(AgentStake, stake_id)
    stake.last_reward_time = datetime.now(UTC) - timedelta(days=days)
    session.add(stake)
    session.commit()
    session.expire_all()


def test_compound_does_not_inflate_amount_beyond_lock(db_session) -> None:
    _agent(db_session)
    stake = _stake(db_session, "200", compound=True)
    _backdate_rewards(db_session, stake.stake_id)
    StakingService(db_session)._calculate_rewards(stake.stake_id)
    db_session.expire_all()
    fresh = db_session.get(AgentStake, stake.stake_id)
    assert fresh.amount == Decimal("200")  # the lock — never more


def test_compound_rewards_still_accrue(db_session) -> None:
    _agent(db_session)
    stake = _stake(db_session, "200", compound=True)
    _backdate_rewards(db_session, stake.stake_id)
    StakingService(db_session)._calculate_rewards(stake.stake_id)
    db_session.expire_all()
    fresh = db_session.get(AgentStake, stake.stake_id)
    assert fresh.accumulated_rewards > Decimal("0")


def test_noncompound_amount_unchanged(db_session) -> None:
    _agent(db_session)
    stake = _stake(db_session, "200", compound=False)
    _backdate_rewards(db_session, stake.stake_id)
    StakingService(db_session)._calculate_rewards(stake.stake_id)
    db_session.expire_all()
    fresh = db_session.get(AgentStake, stake.stake_id)
    assert fresh.amount == Decimal("200")


def test_complete_reports_true_release_not_fictional_penalty(db_session) -> None:
    _agent(db_session)
    stake = _stake(db_session, "200", compound=False)
    svc = StakingService(db_session)
    # end the lock period so unbond is admissible
    raw = db_session.get(AgentStake, stake.stake_id)
    raw.end_time = datetime.now(UTC) - timedelta(seconds=1)
    db_session.add(raw)
    db_session.commit()
    db_session.expire_all()
    svc.unbond_stake(stake.stake_id)
    # completing immediately (within 30 days of unbonding start) — the
    # chain release is the full lock regardless of any "penalty"
    result = svc.complete_unbonding(stake.stake_id)
    assert result["total_amount"] == Decimal("200")
    assert result["penalty"] == Decimal("0")
