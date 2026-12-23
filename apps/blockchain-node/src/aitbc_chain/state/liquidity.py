"""Liquidity pool helpers for the state transition layer.

Defines deterministic pool/treasury accounts and reward math used by
LIQUIDITY_DEPOSIT, LIQUIDITY_WITHDRAW and LIQUIDITY_CLAIM transactions.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal

from sqlmodel import Session

from ..base_models import _to_ait_address
from ..v24_rules import v24_rules_is_active
from aitbc.crypto.signature_recovery import canonical_address
from ..logger import get_logger
from ..models import Account, LiquidityDistribution, LiquidityPool, LiquidityStake

logger = get_logger(__name__)


def _env_or_derived(label: bytes, env_var: str) -> str:
    """Return a canonical address from env or deterministically derived from a label."""
    env = os.getenv(env_var, "")
    if env:
        return canonical_address(env)
    from eth_utils import keccak

    return canonical_address("0x" + keccak(label).hex()[:40])


def pool_main_address() -> str:
    return _env_or_derived(b"aitbc.pool.main", "POOL_MAIN_ADDRESS")


def pool_treasury_address() -> str:
    return _env_or_derived(b"aitbc.pool.treasury", "POOL_TREASURY_ADDRESS")


def pool_emission_address() -> str:
    return _env_or_derived(b"aitbc.pool.emission", "LIQUIDITY_EMISSION_ADDRESS")


# v35 (#5032, AUDIT-BN-LIQUIDITY-APY-REPAID-EVERY-CLAIM-1): at or above this
# state-transition version ``_realize_fixed_apy`` emits only the delta between
# the lifetime APY owed and what the stake has already realized, instead of
# re-paying the whole lifetime accrual on every claim. Below the rung the
# legacy full-lifetime realization replays byte-identically.
LIQUIDITY_APY_DELTA_RUNG = 35

# v39 (#5033, AUDIT-BN-LIQUIDITY-APY-SPREAD-OVER-POOL-1): at or above this
# state-transition version a stake's fixed-APY realization accrues to the
# stake's own ``fixed_rewards_pending`` instead of the pool-wide
# ``reward_per_share`` — a large late depositor can no longer harvest another
# staker's earned yield. Below the rung the pool-split replays identically.
# (Renumbered from v37 after the #5039 collision; v38 is #5048's.)
LIQUIDITY_APY_PER_STAKE_RUNG = 39
# v43 (#5133, AUDIT-BN-FORFEIT-FLAG-TRUTHY-1): at or above this state-transition
# version the withdraw consent ``payload.forfeit_fixed_apy`` counts only when it
# is exactly the boolean ``True`` — pre-rung truthiness accepted the string
# "false" (and "0", 1, "true") as consent, so a type-confused or social-engineered
# signature burned the staker's remaining fixed APY against its reader's intent.
LIQUIDITY_FORFEIT_STRICT_RUNG = 43


def _tier_apy(lock_days: int) -> Decimal:
    """Base APY based on lock tier."""
    if lock_days >= 90:
        return Decimal("0.12")
    if lock_days >= 30:
        return Decimal("0.08")
    if lock_days >= 7:
        return Decimal("0.05")
    return Decimal("0.03")


def _apy_reward_units(amount: int, apy: Decimal, elapsed_seconds: float) -> int:
    """Compute fixed APY reward in compute-units for a given elapsed time."""
    years = Decimal(str(elapsed_seconds)) / Decimal("31536000")  # 365 * 24 * 3600 (true seconds)
    reward = Decimal(amount) * apy * years
    return int(reward.to_integral_value(rounding=ROUND_FLOOR))


def _ensure_pool_accounts(session: Session, chain_id: str) -> dict[str, Account]:
    """Create pool reserve, treasury and emission accounts if missing."""
    accounts: dict[str, Account] = {}
    # Production sessions run autoflush=False: an Account queued by an earlier
    # call in the same transaction is invisible to ``session.get`` (it only
    # sees committed/identity-map rows), so a second call would ``session.add``
    # the same primary key again and surface an IntegrityError at flush
    # instead of a clean verdict. Index pending inserts once and reuse them.
    pending_accounts: dict[tuple[str, str], Account] = {}
    for obj in session.new:
        if isinstance(obj, Account):
            pending_accounts[(obj.chain_id, _to_ait_address(obj.address))] = obj
    for addr in (pool_main_address(), pool_treasury_address(), pool_emission_address()):
        ait_addr = _to_ait_address(addr)
        account = session.get(Account, (chain_id, ait_addr))
        persistent = account is not None
        if account is None:
            account = pending_accounts.get((chain_id, ait_addr))
        if not account:
            account = Account(chain_id=chain_id, address=ait_addr, balance=0, nonce=0)
            session.add(account)
            pending_accounts[(chain_id, ait_addr)] = account
        elif persistent and v24_rules_is_active():
            # #1314 V6: fence — flush pending writes, then expire+reload so
            # downstream ORM ``balance +/-=`` mutations compute on committed
            # state, not an identity-map snapshot taken before same-block
            # raw-SQL writes.
            session.flush()
            session.expire(account)
            refreshed = session.get(Account, (chain_id, ait_addr))
            if refreshed is not None:
                account = refreshed
        accounts[ait_addr] = account
    return accounts


def _get_or_create_pool(session: Session, chain_id: str, pool_id: str = "main") -> LiquidityPool:
    """Return the pool row, creating it with zero state if it does not exist."""
    pool = session.get(LiquidityPool, (pool_id, chain_id))
    if not pool:
        pool = LiquidityPool(
            pool_id=pool_id,
            chain_id=chain_id,
            token="AIT",
            total_staked=0,
            reward_per_share=Decimal("0"),
            status="active",
        )
        session.add(pool)
        session.flush()
    return pool


def _scaled_reward_per_share_increment(amount: int, total_staked: int) -> Decimal:
    """Return the reward-per-share increment for a distribution of ``amount``.

    Uses direct Decimal division without extra scaling; ``reward_per_share`` is
    kept as a high-precision Decimal.
    """
    if total_staked <= 0 or amount <= 0:
        return Decimal("0")
    return Decimal(amount) / Decimal(total_staked)


def _distribute_to_pool(
    session: Session,
    chain_id: str,
    pool_id: str,
    amount_units: int,
    source: str,
) -> bool:
    """Add fee/emission rewards to the global reward-per-share for a pool.

    The amount must already have been transferred into ``pool_treasury_address()``
    before this helper is called, so the treasury account balance matches the
    rewards tracked by reward_per_share.
    """
    if amount_units <= 0:
        return True
    pool = _get_or_create_pool(session, chain_id, pool_id)
    if pool.total_staked <= 0:
        # No active stakes yet; keep the distribution as treasury balance.
        logger.info("Pool %s has no active stakes; %s reward %s held in treasury", pool_id, source, amount_units)
        return True

    reward_before = pool.reward_per_share
    increment = _scaled_reward_per_share_increment(amount_units, pool.total_staked)
    pool.reward_per_share += increment
    pool.last_distribution_at = datetime.now(UTC)
    pool.updated_at = datetime.now(UTC)
    session.add(pool)

    dist = LiquidityDistribution(
        chain_id=chain_id,
        pool_id=pool_id,
        amount=amount_units,
        source=source,
        reward_per_share_before=reward_before,
        reward_per_share_after=pool.reward_per_share,
        total_staked=pool.total_staked,
    )
    session.add(dist)
    logger.info(
        "Distributed %s compute-units to pool %s from %s; rps %s -> %s",
        amount_units,
        pool_id,
        source,
        reward_before,
        pool.reward_per_share,
    )
    return True


def _fixed_apy_lifetime_units(stake: LiquidityStake, now: datetime | None = None) -> int:
    """The lifetime fixed-APY units owed to ``stake`` at ``now`` — the pure
    accrual arithmetic ``_realize_fixed_apy`` realizes deltas against and the
    #5068 withdraw-refusal measures the emission shortfall against. ``now``
    is the sealed block-header timestamp on the consensus path, wall clock
    only for pre-v18 replay and queue-time estimators.
    """
    created = stake.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    elapsed = ((now or datetime.now(UTC)) - created).total_seconds()
    apy = _tier_apy(stake.lock_days)
    return _apy_reward_units(stake.amount, apy, elapsed)


def _realize_fixed_apy(
    session: Session,
    chain_id: str,
    pool: LiquidityPool,
    stake: LiquidityStake,
    now: datetime | None = None,
    *,
    block_version: int | None = None,
) -> int:
    """Realize fixed APY for a stake by moving emission treasury into the pool reward pool.

    ``now`` is the sealed block-header timestamp on the v18+ apply path —
    the accrual window is then a pure function of (transaction, prior state,
    block header). ``None`` keeps the wall-clock behaviour for pre-v18
    replay and queue-time RPC callers.

    ``block_version`` selects the realization semantics. At or above
    ``LIQUIDITY_APY_DELTA_RUNG`` (v35, #5032) the emission is the delta between
    the lifetime APY owed and the stake's ``fixed_rewards_realized`` watermark —
    repeated claims no longer re-pay the whole lifetime accrual, and an emission
    shortfall pays what the account holds with the remainder staying accrued.
    Below the rung the legacy full-lifetime emission replays byte-identically
    (watermark untouched). ``None`` — non-consensus readers estimating pending
    rewards — uses the post-rung semantics, since an estimate should reflect
    what a claim would pay under current rules.

    Returns the number of compute-units added to the pool reward-per-share.
    """
    if stake.status != "active" or stake.amount <= 0:
        return 0
    lifetime = _fixed_apy_lifetime_units(stake, now)
    delta_semantics = block_version is None or block_version >= LIQUIDITY_APY_DELTA_RUNG
    if delta_semantics:
        fixed = lifetime - stake.fixed_rewards_realized
    else:
        fixed = lifetime
    if fixed <= 0:
        return 0

    accounts = _ensure_pool_accounts(session, chain_id)
    emission = accounts[pool_emission_address()]
    treasury = accounts[pool_treasury_address()]
    if emission.balance < fixed:
        if not delta_semantics:
            # Emission treasury empty: fixed APY cannot be paid this time.
            logger.warning("Emission treasury shortfall for stake %s: %s < %s", stake.stake_id, emission.balance, fixed)
            return 0
        # Post-rung: pay what the emission account holds; the unpaid remainder
        # stays accrued in the watermark and realizes once emission refills.
        fixed = emission.balance
        if fixed <= 0:
            return 0

    emission.balance -= fixed
    treasury.balance += fixed
    session.add(emission)
    session.add(treasury)
    if delta_semantics:
        stake.fixed_rewards_realized += fixed
        session.add(stake)

    # v39: the realization belongs to this stake — credit its own pending
    # balance instead of diluting it into the pool-wide share. ``None``
    # (non-consensus reward estimates) uses post-rung semantics, matching
    # what a claim would pay under current rules.
    if block_version is None or block_version >= LIQUIDITY_APY_PER_STAKE_RUNG:
        stake.fixed_rewards_pending += fixed
        session.add(stake)
    else:
        _distribute_to_pool(session, chain_id, stake.pool_id, fixed, "emission")
    return fixed


def _pending_rewards(stake: LiquidityStake, pool: LiquidityPool) -> int:
    """Compute fee-share + fixed-APY rewards pending for a stake.

    Caller must have already called ``_realize_fixed_apy`` if it wants APY
    included in ``pool.reward_per_share``.
    """
    if stake.status != "active" or stake.amount <= 0:
        return 0
    share_units = int(
        (Decimal(stake.amount) * (pool.reward_per_share - stake.reward_per_share_at_stake)).to_integral_value(
            rounding=ROUND_FLOOR
        )
    )
    # ``fixed_rewards_pending`` is written only post-v39, so reading it
    # unconditionally is a no-op on pre-rung state and legacy replay.
    return max(0, share_units - stake.rewards_claimed) + stake.fixed_rewards_pending


def _generate_stake_id() -> str:
    return f"liq_{secrets.token_hex(8)}"
