"""Pin tests for #5032 (AUDIT-BN-LIQUIDITY-APY-REPAID-EVERY-CLAIM-1).

``_realize_fixed_apy`` used to compute the fixed-APY emission from
``stake.created_at`` on every call and record nothing about what was already
realised, so every LIQUIDITY_CLAIM — and the final withdraw — re-paid the
whole lifetime APY. The fix tracks the realised amount per stake
(``fixed_rewards_realized``) and emits only the delta, gated behind the v35
state-transition rung so historical blocks replay identically.

Done-when from the audit: N claims plus a withdraw pay the same total as one
withdraw, within rounding.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal


from aitbc_chain.base_models import _to_ait_address
from aitbc_chain.models import Account, LiquidityPool, LiquidityStake
from aitbc_chain.state.liquidity import pool_emission_address, pool_main_address, pool_treasury_address
from aitbc_chain.state.liquidity_transition import apply_liquidity_claim, apply_liquidity_withdraw

CHAIN = "test-chain"
SENDER = "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb"
# 36e6 units at the 30-day tier (apy 0.08) accrues exactly
# floor(36e6 * 0.08 * 86400 / 31536000) = 7890 units per day.
STAKE_AMOUNT = 36_000_000
DAY = 86_400
PER_DAY = 7890

T0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def _seed(session, *, emission_balance: int = 1_000_000, created_at=T0) -> LiquidityStake:
    sender = Account(chain_id=CHAIN, address=SENDER, balance=100_000_000, nonce=0)
    pool = LiquidityPool(
        pool_id="main",
        chain_id=CHAIN,
        token="AIT",
        total_staked=STAKE_AMOUNT,
        reward_per_share=Decimal("0"),
        status="active",
    )
    stake = LiquidityStake(
        stake_id="liq_pin5032",
        chain_id=CHAIN,
        pool_id="main",
        address=_to_ait_address(SENDER),
        amount=STAKE_AMOUNT,
        lock_days=30,
        locked_until=created_at,  # unlocked: withdraws are not lock-gated in these tests
        reward_per_share_at_stake=Decimal("0"),
        rewards_claimed=0,
        status="active",
        created_at=created_at,
    )
    session.add(sender)
    session.add(pool)
    session.add(stake)
    session.commit()
    for addr, bal in (
        (pool_main_address(), STAKE_AMOUNT),
        (pool_treasury_address(), 0),
        (pool_emission_address(), emission_balance),
    ):
        session.add(Account(chain_id=CHAIN, address=addr, balance=bal, nonce=0))
    session.commit()
    return stake


def _claim(session, stake_id: str, when: datetime, *, version: int = 35, tag: str = "aa") -> tuple[bool, str, int]:
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    before = acct.balance
    tx = {"from": SENDER, "to": SENDER, "fee": 0, "payload": {"pool_id": "main", "stake_id": stake_id}}
    ok, msg = apply_liquidity_claim(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    return ok, msg, acct.balance - before


def _withdraw(session, stake_id: str, when: datetime, *, version: int = 35, tag: str = "bb") -> tuple[bool, str, int]:
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    before = acct.balance
    tx = {"from": SENDER, "to": SENDER, "fee": 0, "payload": {"pool_id": "main", "stake_id": stake_id}}
    ok, msg = apply_liquidity_withdraw(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    # The withdraw returns principal + rewards; the reward part is the gain over principal.
    gain = acct.balance - before
    return ok, msg, gain - STAKE_AMOUNT


def test_second_claim_same_timestamp_pays_nothing_new(session):
    """The audit's core repro: two claims at the same block time must not both
    pay the full lifetime APY — the second realizes zero new accrual."""
    stake = _seed(session)
    day1 = T0 + timedelta(days=1)
    ok1, msg1, paid1 = _claim(session, stake.stake_id, day1)
    assert ok1, msg1
    assert paid1 == PER_DAY
    ok2, msg2, paid2 = _claim(session, stake.stake_id, day1, tag="cc")
    assert ok2, msg2
    assert paid2 == 0, f"second same-time claim re-paid {paid2} units of already-realized APY"


def test_five_claims_accrue_only_new_time(session):
    """Five successive daily claims pay one day of accrual each — not five
    times the growing lifetime total. Total after 5 days = 5 * PER_DAY."""
    stake = _seed(session)
    total = 0
    for day in range(1, 6):
        ok, msg, paid = _claim(session, stake.stake_id, T0 + timedelta(days=day), tag=f"{day:02x}" * 2)
        assert ok, msg
        total += paid
    # No drift: the running total of delta emissions equals the floored
    # lifetime accrual exactly (individual days alternate 7890/7891 as the
    # floor boundary crosses). Pre-fix this total was 5x the growing lifetime.
    lifetime_5d = int(Decimal(STAKE_AMOUNT) * Decimal("0.08") * Decimal(5 * DAY) / Decimal("31536000"))
    assert total == lifetime_5d, f"5 daily claims paid {total}, expected exact lifetime accrual {lifetime_5d}"


def test_claim_then_withdraw_equals_withdraw_only(session):
    """The audit's done-when: claim at day 1 then withdraw at day 5 pays the
    same total reward as a lone withdraw at day 5, within rounding."""
    stake = _seed(session)
    _ok, _msg, claimed = _claim(session, stake.stake_id, T0 + timedelta(days=1))
    ok, msg, withdraw_reward = _withdraw(session, stake.stake_id, T0 + timedelta(days=5))
    assert ok, msg
    total_with_claim = claimed + withdraw_reward
    lone_withdraw = int(Decimal(STAKE_AMOUNT) * Decimal("0.08") * Decimal(5 * DAY) / Decimal("31536000"))
    assert abs(total_with_claim - lone_withdraw) <= 2, (
        f"claim+withdraw total {total_with_claim} vs lone withdraw {lone_withdraw} — double-payment persists"
    )


def test_emission_shortfall_pays_partial_and_remainder_accrues(session):
    """Related defect from the audit: an emission account one unit short used
    to skip the whole APY, and the skipped amount never came back. Post-fix a
    shortfall pays what emission holds and the remainder stays accrued."""
    # Emission covers only part of the day-1 accrual.
    stake = _seed(session, emission_balance=PER_DAY - 100)
    day1 = T0 + timedelta(days=1)
    ok1, msg1, paid1 = _claim(session, stake.stake_id, day1)
    assert ok1, msg1
    assert paid1 == PER_DAY - 100, f"shortfall claim paid {paid1}, expected partial {PER_DAY - 100}"
    # Top up emission; the unpaid 100 units plus day-2 accrual must realize.
    emission = session.get(Account, (CHAIN, pool_emission_address()))
    emission.balance += 1_000_000
    session.add(emission)
    session.commit()
    ok2, msg2, paid2 = _claim(session, stake.stake_id, T0 + timedelta(days=2), tag="dd")
    assert ok2, msg2
    assert paid2 == PER_DAY + 100, f"post-refill claim paid {paid2}, expected remainder+accrual {PER_DAY + 100}"


def test_pre_rung_replay_keeps_legacy_semantics(session):
    """Below the v35 rung the legacy full-lifetime realization must replay
    byte-identically — including its double-pay behaviour — so historical
    blocks verify on the fixed binary."""
    stake = _seed(session)
    day1 = T0 + timedelta(days=1)
    ok1, _msg1, paid1 = _claim(session, stake.stake_id, day1, version=34)
    ok2, _msg2, paid2 = _claim(session, stake.stake_id, day1, version=34, tag="cc")
    assert ok1 and ok2
    assert paid1 == PER_DAY
    # Legacy semantics: the second same-time claim re-pays the full amount.
    assert paid2 == PER_DAY, f"pre-rung replay diverged: second claim paid {paid2}, legacy expects {PER_DAY}"


def test_realized_watermark_is_persistent_and_monotonic(session):
    """The per-stake watermark records what was realized and never decreases."""
    stake = _seed(session)
    _claim(session, stake.stake_id, T0 + timedelta(days=1))
    row = session.get(LiquidityStake, (stake.stake_id, CHAIN))
    first = row.fixed_rewards_realized
    assert first == PER_DAY, f"watermark {first} after first claim, expected {PER_DAY}"
    _claim(session, stake.stake_id, T0 + timedelta(days=2), tag="ee")
    session.expire_all()
    row = session.get(LiquidityStake, (stake.stake_id, CHAIN))
    assert row.fixed_rewards_realized == 2 * PER_DAY
    assert row.fixed_rewards_realized >= first
