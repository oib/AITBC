"""#5068 pins — AUDIT-BN-LIQUIDITY-WITHDRAW-SHORTFALL-FORFEIT-1.

At v35+ a liquidity withdraw during an emission shortfall closes the stake
and forfeits the unpaid fixed APY (gap in #5032): ``_realize_fixed_apy``
pays only what the emission account holds and raises the watermark by that
much, then ``apply_liquidity_withdraw`` marks the stake ``withdrawn`` — and
since realization requires an active stake, no later transaction can ever
realize the remainder. Reproduced by the auditor at 1000 AIT/365 days:
emission 0 → APY paid 0, stake closed; emission 15 of 30 owed → 15 paid,
the other 15 gone forever.

The fix (the audit's first option): at or above the v35 rung the withdraw
refuses while the emission account cannot cover the full delta owed —
unless the payload carries ``forfeit_fixed_apy: true``, the user-signed
deliberate exit the audit requires alongside. Nothing changes below the
rung (legacy full-lifetime semantics replay byte-identically) and v35 is
unset fleet-wide, so the rule lands inside the unarmed rung with no new
activation height.

Pins default to ``block_version=40`` — the realistic configuration once the
dormant rungs arm together (v35 delta semantics + v39 per-stake pending, so
the realized amounts are exact rather than share-rounded); the rung
boundary itself is pinned explicitly at 34/35.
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
# Same arithmetic as the #5032 pins: 36e6 units at the 30-day tier (apy 0.08)
# accrues exactly floor(36e6 * 0.08 * 86400 / 31536000) = 7890 units per day.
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
        stake_id="liq_pin5068",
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


def _withdraw(
    session,
    stake_id: str,
    when: datetime,
    *,
    version: int = 40,
    tag: str = "bb",
    forfeit: bool | None = None,
) -> tuple[bool, str, int]:
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    before = acct.balance
    payload: dict = {"pool_id": "main", "stake_id": stake_id}
    if forfeit is not None:
        payload["forfeit_fixed_apy"] = forfeit
    tx = {"from": SENDER, "to": SENDER, "fee": 0, "payload": payload}
    ok, msg = apply_liquidity_withdraw(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    acct = session.get(Account, (CHAIN, _to_ait_address(SENDER)))
    gain = acct.balance - before
    return ok, msg, gain - STAKE_AMOUNT


def _emission(session) -> int:
    return session.get(Account, (CHAIN, pool_emission_address())).balance


# --------------------------------------------------------------------------
# Defect pins — decisive pre-fix (the forfeiting withdraw is accepted today)
# --------------------------------------------------------------------------


def test_withdraw_full_shortfall_refused(session):
    """The audit's first repro: emission empty, one day of APY owed — the
    withdraw must refuse rather than close the stake with zero APY paid."""
    stake = _seed(session, emission_balance=0)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1)
    assert not ok, "pre-fix the withdraw closes the stake and forfeits the full APY — the defect"
    assert "emission" in msg.lower() or "fixed" in msg.lower() or "apy" in msg.lower()


def test_withdraw_partial_shortfall_refused(session):
    """The audit's second repro: emission covers half the delta — partial
    coverage is still a forfeit of the remainder, so the withdraw refuses."""
    stake = _seed(session, emission_balance=PER_DAY // 2)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1)
    assert not ok, "pre-fix the withdraw pays half and forfeits the rest — the defect"


def test_forfeit_false_does_not_escape(session):
    """Only an explicit ``true`` escapes — a false flag keeps the refusal."""
    stake = _seed(session, emission_balance=0)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1, forfeit=False)
    assert not ok, "a false forfeit flag must not bypass the refusal"


# --------------------------------------------------------------------------
# Semantics pins — what the fix must preserve
# --------------------------------------------------------------------------


def test_refused_withdraw_preserves_stake_and_later_pays_in_full(session):
    """The no-forfeit property: after a refusal the stake is still active
    with its watermark intact, and once emission refills the withdraw pays
    every unit of the APY owed."""
    stake = _seed(session, emission_balance=0)
    day1 = T0 + timedelta(days=1)
    ok, msg, _ = _withdraw(session, stake.stake_id, day1)
    assert not ok
    refreshed = session.get(LiquidityStake, (stake.stake_id, CHAIN))
    assert refreshed.status == "active", "a refused withdraw must not close the stake"
    assert refreshed.fixed_rewards_realized == 0, "a refused withdraw must not touch the watermark"
    # Emission refills; the retry pays the full delta.
    emission_acct = session.get(Account, (CHAIN, pool_emission_address()))
    emission_acct.balance = PER_DAY * 2
    session.add(emission_acct)
    session.commit()
    ok, msg, reward = _withdraw(session, stake.stake_id, day1, tag="cc")
    assert ok, msg
    assert reward == PER_DAY, f"the refill withdraw must pay the full {PER_DAY}, paid {reward}"


def test_forfeit_true_is_the_deliberate_exit(session):
    """The audit's required escape: the signed forfeit flag takes the
    principal plus whatever the emission account can cover and closes the
    stake — the remainder is deliberately abandoned."""
    stake = _seed(session, emission_balance=PER_DAY // 2)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1, forfeit=True)
    assert ok, f"the deliberate forfeit must proceed: {msg}"
    assert reward == PER_DAY // 2, f"forfeit pays what emission covers, paid {reward}"
    refreshed = session.get(LiquidityStake, (stake.stake_id, CHAIN))
    assert refreshed.status == "withdrawn"


# --------------------------------------------------------------------------
# Control pins — pass pre- and post-fix (honest paths untouched)
# --------------------------------------------------------------------------


def test_full_coverage_withdraw_accepted(session):
    """Emission covers the delta in full — no shortfall, no refusal, exactly
    the pre-fix payout."""
    stake = _seed(session, emission_balance=PER_DAY * 2)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1)
    assert ok, msg
    assert reward == PER_DAY


def test_exact_coverage_is_not_a_shortfall(session):
    """Boundary: emission equal to the delta owed pays in full — the refusal
    needs strict inequality."""
    stake = _seed(session, emission_balance=PER_DAY)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1)
    assert ok, msg
    assert reward == PER_DAY


def test_nothing_owed_never_refuses(session):
    """Zero elapsed accrual means nothing can be forfeited — the withdraw
    proceeds even with an empty emission account."""
    stake = _seed(session, emission_balance=0)
    ok, msg, reward = _withdraw(session, stake.stake_id, T0)
    assert ok, msg
    assert reward == 0


def test_below_rung_behavior_unchanged(session):
    """Replay safety: at v34 the legacy shortfall shape stays byte-identical
    — the withdraw is accepted and pays no fixed APY (the pre-rung
    watermark never moves, so nothing is permanently forfeited there)."""
    stake = _seed(session, emission_balance=0)
    day1 = T0 + timedelta(days=1)
    ok, msg, reward = _withdraw(session, stake.stake_id, day1, version=34)
    assert ok, f"pre-rung history must replay unchanged: {msg}"
    assert reward == 0


def test_claim_never_refused_by_shortfall(session):
    """Claims do not close the stake — they keep the partial-payment
    semantics the rung designed, refusal-free."""
    stake = _seed(session, emission_balance=PER_DAY // 2)
    day1 = T0 + timedelta(days=1)
    tx = {"from": SENDER, "to": SENDER, "fee": 0, "payload": {"pool_id": "main", "stake_id": stake.stake_id}}
    ok, msg = apply_liquidity_claim(session, CHAIN, tx, "0x" + "dd" * 32, None, block_version=40, block_time=day1)
    assert ok, msg
