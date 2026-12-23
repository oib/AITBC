"""#5132 (AUDIT-BN-V35-WITHOUT-V39-1) pins: the v35+v39 composition.

The audit's tested table (node2, X stakes 1000 AIT for 365 days at 3%, owed
30 AIT; Y joins with 3000 AIT 60 seconds before the claim):

    v33:          X total after claims 1/2/3 = 7.5 / 15 / 22.5
    v35 alone:    7.5 / 7.5 / 7.5   <- the robbery: the watermark marks the
                                       whole accrual paid while X received
                                       only the pool-diluted share
    v35+v39:      30 / 30 / 30      <- the wanted result

The fleet pins v35 at 69000. v35 alone is unacceptable: v39 must activate at
the same height (the cascade makes one height activate both). This file pins
the wanted composition result with the audit's exact scenario shape, and
documents the defect-zone mechanism that forced the decision.

Units follow the #5033 harness: X 36e6 units at the 90-day tier (apy 0.12),
one-year accrual exactly 4.32e6 — rounding-free. Y is 3x X, joining 60
seconds before the claim, exactly the audit's late large depositor.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from aitbc_chain.base_models import _to_ait_address
from aitbc_chain.models import Account, LiquidityPool, LiquidityStake
from aitbc_chain.state.liquidity import pool_emission_address, pool_main_address, pool_treasury_address
from aitbc_chain.state.liquidity_transition import apply_liquidity_claim

CHAIN = "test-chain"
X_ADDR = "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb1"
Y_ADDR = "0x842d35Cc6634C0532925a3b844Bc9e7595f0bEb2"
T0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
X_AMOUNT = 36_000_000
Y_AMOUNT = 108_000_000
YEAR = 31_536_000
X_YEAR_ACCRUAL = 4_320_000


import pytest


def _seed_pool(session, *, emission_balance: int = 100_000_000) -> LiquidityPool:
    pool = LiquidityPool(
        pool_id="main",
        chain_id=CHAIN,
        token="AIT",
        total_staked=0,
        reward_per_share=Decimal("0"),
        status="active",
    )
    session.add(pool)
    for addr, bal in (
        (pool_main_address(), 10**12),
        (pool_treasury_address(), 0),
        (pool_emission_address(), emission_balance),
    ):
        session.add(Account(chain_id=CHAIN, address=addr, balance=bal, nonce=0))
    for addr in (X_ADDR, Y_ADDR):
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(addr), balance=100_000_000, nonce=0))
    session.commit()
    return pool


@pytest.fixture(autouse=True)
def _pool(session):
    _seed_pool(session)


def _add_stake(session, stake_id, address, amount, created_at, *, lock_days=365):
    stake = LiquidityStake(
        stake_id=stake_id,
        chain_id=CHAIN,
        pool_id="main",
        address=_to_ait_address(address),
        amount=amount,
        lock_days=lock_days,
        locked_until=created_at,
        reward_per_share_at_stake=Decimal("0"),
        rewards_claimed=0,
        status="active",
        created_at=created_at,
    )
    pool = session.get(LiquidityPool, ("main", CHAIN))
    pool.total_staked += amount
    session.add(stake)
    session.add(pool)
    session.commit()
    return stake


def _claim(session, address, stake_id, when, *, version, tag="aa"):
    acct = session.get(Account, (CHAIN, _to_ait_address(address)))
    before = acct.balance
    tx = {"from": address, "to": address, "fee": 0, "payload": {"pool_id": "main", "stake_id": stake_id}}
    ok, msg = apply_liquidity_claim(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    acct = session.get(Account, (CHAIN, _to_ait_address(address)))
    return ok, msg, acct.balance - before


class TestWantedCompositionResult:
    """The audit's demanded pin: two stakers, v35 active, the wanted result —
    which only the v35+v39 composition produces."""

    def test_x_keeps_full_accrual_across_repeated_claims(self, session):
        """version=39 is the fleet's target state: v35 watermark AND v39
        attribution both active. X's first claim pays the full year accrual —
        undiluted by Y — and repeat claims pay nothing further because the
        accrual is genuinely realized, not because it was stolen."""
        _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
        _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, T0 + timedelta(seconds=YEAR - 60))
        when = T0 + timedelta(seconds=YEAR)
        ok1, _m1, paid1 = _claim(session, X_ADDR, "liq_x", when, version=39, tag="aa")
        assert ok1
        assert paid1 == X_YEAR_ACCRUAL, "X must receive its full accrual undiluted — the wanted result"
        ok2, _m2, paid2 = _claim(session, X_ADDR, "liq_x", when, version=39, tag="bb")
        assert paid2 == 0, "the watermark blocks re-payment — no new time has accrued"
        ok3, _m3, paid3 = _claim(session, X_ADDR, "liq_x", when, version=39, tag="cc")
        assert paid3 == 0
        assert paid1 + paid2 + paid3 == X_YEAR_ACCRUAL, "the audit's 30/30/30 row: cumulative claims total exactly the accrual"

    def test_y_does_not_harvest_xs_accrual(self, session):
        """The mirror half: the late large depositor's own claim carries only
        its own seconds of accrual — nothing of X's year."""
        _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
        _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, T0 + timedelta(seconds=YEAR - 60))
        when = T0 + timedelta(seconds=YEAR)
        _claim(session, X_ADDR, "liq_x", when, version=39, tag="aa")
        ok, _m, paid_y = _claim(session, Y_ADDR, "liq_y", when, version=39, tag="dd")
        assert ok
        # Y's own 60 seconds at 3x the stake and same tier: floor(108e6 * 0.12 * 60/31536000) = 24 units.
        # Anything approaching X's 4.32e6 means the harvest survived.
        assert paid_y < X_YEAR_ACCRUAL // 100, f"Y harvested {paid_y} — the pool-dilution leak survived"
        assert paid_y <= 30, "Y's own 60-second accrual is tens of units, never thousands"


class TestDefectZoneDocumentation:
    """Why the decision was forced: version 35-38 — v35 watermark active
    WITHOUT v39 attribution — strands the owner's unpaid remainder forever."""

    def test_v35_alone_strands_the_owner(self, session):
        """The audit's v35-alone row, mechanistically: X's claim pays only the
        pool-diluted share, yet the watermark marks the whole accrual realized —
        the remainder can never reach X. This pin documents the robbery shape;
        it is NOT the fleet's target state and exists so a future refactor
        cannot silently re-enter the defect zone."""
        _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
        _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, T0 + timedelta(seconds=YEAR - 60))
        when = T0 + timedelta(seconds=YEAR)
        ok1, _m1, paid1 = _claim(session, X_ADDR, "liq_x", when, version=35, tag="aa")
        assert ok1
        assert 0 < paid1 < X_YEAR_ACCRUAL, "in the defect zone X receives only the diluted share"
        ok2, _m2, paid2 = _claim(session, X_ADDR, "liq_x", when, version=35, tag="bb")
        assert paid2 == 0, "the watermark consumed the whole accrual — the remainder is unreachable"
        stake = session.get(LiquidityStake, ("liq_x", CHAIN))
        assert stake.fixed_rewards_realized >= X_YEAR_ACCRUAL - paid1, "the watermark marks value X never received"
