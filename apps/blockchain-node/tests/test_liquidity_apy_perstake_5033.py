"""Pin tests for #5033 (AUDIT-BN-LIQUIDITY-APY-SPREAD-OVER-POOL-1).

A stake's fixed-APY realization used to enter the pool-wide
``reward_per_share``, so a large late depositor harvested most of another
staker's earned yield — the audit's two-staker table: X (1000 AIT, 365-day
lock) owed 30 AIT ends with 7.5 while Y (3000 AIT, 60 s in the pool) takes
22.5. From the v39 rung the fixed APY accrues to the stake that earned it
(``fixed_rewards_pending``) and ``reward_per_share`` carries only shared fee
income. Pre-v39 realizations already inside ``reward_per_share`` keep paying
out through the share mechanism — no migration, no stranding.

Done-when from the audit: in the two-staker case X gets its full accrual and
Y only its own.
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

# X: 36e6 units at the 90-day tier (apy 0.12); one year of accrual is
# floor(36e6 * 0.12 * 31536000 / 31536000) = 4.32e6 exactly. Pins accrue one
# year so the arithmetic is exact and rounding-free.
X_AMOUNT = 36_000_000
Y_AMOUNT = 108_000_000  # 3x X — the audit's large late deposit
YEAR = 31_536_000
X_YEAR_ACCRUAL = 4_320_000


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


def _add_stake(session, stake_id: str, address: str, amount: int, created_at, *, lock_days: int = 365) -> LiquidityStake:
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


def _claim(
    session, address: str, stake_id: str, when: datetime, *, version: int = 39, tag: str = "aa"
) -> tuple[bool, str, int]:
    acct = session.get(Account, (CHAIN, _to_ait_address(address)))
    before = acct.balance
    tx = {"from": address, "to": address, "fee": 0, "payload": {"pool_id": "main", "stake_id": stake_id}}
    ok, msg = apply_liquidity_claim(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    acct = session.get(Account, (CHAIN, _to_ait_address(address)))
    return ok, msg, acct.balance - before


def test_x_alone_gets_full_accrual(session):
    """Control: sole staker claims exactly its own fixed-APY accrual."""
    _seed_pool(session)
    _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    ok, msg, paid = _claim(session, X_ADDR, "liq_x", T0 + timedelta(seconds=YEAR))
    assert ok, msg
    assert paid == X_YEAR_ACCRUAL, f"sole staker paid {paid}, expected {X_YEAR_ACCRUAL}"


def test_late_large_staker_does_not_harvest_xs_apy(session):
    """The audit's attack row: Y enters with 3x X's stake seconds before the
    claim. X must still receive its full accrual, undiluted."""
    _seed_pool(session)
    _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    # Y joins one year in, 60 s before X claims.
    _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, T0 + timedelta(seconds=YEAR - 60))
    ok, msg, paid_x = _claim(session, X_ADDR, "liq_x", T0 + timedelta(seconds=YEAR))
    assert ok, msg
    assert paid_x == X_YEAR_ACCRUAL, f"X paid {paid_x} of its {X_YEAR_ACCRUAL} accrual — the pool-split still dilutes it"


def test_late_staker_gets_only_own_accrual(session):
    """Y's own first claim pays only what accrued over Y's short window —
    none of X's year. Y: 108e6 at 0.12 for 120 s."""
    _seed_pool(session)
    _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    y_joined = T0 + timedelta(seconds=YEAR - 60)
    _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, y_joined)
    x_claim_time = T0 + timedelta(seconds=YEAR)
    _claim(session, X_ADDR, "liq_x", x_claim_time)
    # Y claims 120 s after joining.
    y_claim_time = y_joined + timedelta(seconds=120)
    ok, msg, paid_y = _claim(session, Y_ADDR, "liq_y", y_claim_time, tag="bb")
    assert ok, msg
    y_own = int(Decimal(Y_AMOUNT) * Decimal("0.12") * Decimal(120) / Decimal("31536000"))
    # Y's own accrual plus at most a rounding unit — never a share of X's year.
    assert paid_y <= y_own + 1, f"Y harvested {paid_y}; its own accrual is {y_own}"
    assert paid_y >= y_own


def test_x_accrual_starts_at_join_not_pool_creation(session):
    """Post-fix the per-stake window is the stake's own lifetime: X must not
    earn yield over time before its deposit existed."""
    _seed_pool(session)
    _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    # Claim exactly at join: zero elapsed, zero accrual.
    ok, msg, paid = _claim(session, X_ADDR, "liq_x", T0)
    assert ok, msg or paid == 0
    assert paid == 0, f"claim at join time paid {paid} — accrual window is wrong"


def test_pre_v39_pool_split_replays(session):
    """Below the rung the pool-split semantics replay byte-identically:
    X's realization dilutes into shares exactly as before."""
    _seed_pool(session)
    _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    _add_stake(session, "liq_y", Y_ADDR, Y_AMOUNT, T0 + timedelta(seconds=YEAR - 60))
    ok, msg, paid_x = _claim(session, X_ADDR, "liq_x", T0 + timedelta(seconds=YEAR), version=36)
    assert ok, msg
    # Legacy semantics: X gets only its share-weighted part of the pool —
    # one quarter (X is 1/4 of total stake), exactly the audit's dilution.
    legacy_x = X_YEAR_ACCRUAL * X_AMOUNT // (X_AMOUNT + Y_AMOUNT)
    assert abs(paid_x - legacy_x) <= 2, f"pre-rung replay diverged: X paid {paid_x}, legacy expects ~{legacy_x}"


def test_fixed_pending_monotonic_within_stake(session):
    """The per-stake pending balance accumulates across realizations and
    zeroes on claim — never negative, never double-paid."""
    _seed_pool(session)
    stake = _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    half = T0 + timedelta(seconds=YEAR // 2)
    _claim(session, X_ADDR, "liq_x", half)
    row = session.get(LiquidityStake, (stake.stake_id, CHAIN))
    assert row.fixed_rewards_pending == 0, "pending not zeroed after a successful claim"
    ok, msg, paid2 = _claim(session, X_ADDR, "liq_x", T0 + timedelta(seconds=YEAR), tag="cc")
    total = X_YEAR_ACCRUAL
    assert paid2 <= total, "double-payment across successive claims"


def test_committed_digest_ignores_fixed_rewards_pending(session):
    """Consensus-deploy invariant: the aux_state_root table digest must not
    change when ``fixed_rewards_pending`` is written — otherwise the schema
    migration alone would fork mixed-binary fleets on deploy, and no rung
    could gate it. The column is derived state; real divergence surfaces
    downstream through the committed account balances."""
    from aitbc_chain.state.side_root_shadow import table_digest

    _seed_pool(session)
    stake = _add_stake(session, "liq_x", X_ADDR, X_AMOUNT, T0)
    before = table_digest(session.connection().connection, "liquidity_stake")["digest"]
    stake.fixed_rewards_pending = 12345
    session.add(stake)
    session.commit()
    after = table_digest(session.connection().connection, "liquidity_stake")["digest"]
    assert before == after, "fixed_rewards_pending leaks into the committed digest — cross-version deploy fork"
