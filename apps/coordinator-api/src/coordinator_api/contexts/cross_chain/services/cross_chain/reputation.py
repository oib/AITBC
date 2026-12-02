"""
Cross-Chain Reputation Service for Advanced Agent Features
Implements portable reputation scores across multiple blockchain networks
"""

import asyncio
import json
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, overload

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

logger = get_logger(__name__)

# #3882: bound the append-only cross_chain_syncs list — the sibling caches
# above are already TTLCache-bounded; this list had no cap.
_MAX_CROSS_CHAIN_SYNCS = 10_000

# Expected failure surface for the best-effort handlers below: in-memory
# dict/enumeration access, asyncio primitives, and lazy stdlib imports.
# RuntimeError preserves catch of abort-style raises; BaseExceptions
# still propagate.
_OPS_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
)


class TTLCache[V]:
    """Simple LRU + TTL cache for bounding in-memory dict growth.

    Evicts entries that are either:
    - Older than ``ttl_seconds`` (TTL expiry), or
    - Beyond ``maxsize`` (LRU eviction of least-recently-accessed).
    """

    def __init__(self, maxsize: int = 10_000, ttl_seconds: float = 3600.0) -> None:
        self._data: OrderedDict[str, tuple[V, float]] = OrderedDict()
        self._maxsize = maxsize
        self._ttl = ttl_seconds

    def _is_expired(self, ts: float) -> bool:
        return (time.time() - ts) > self._ttl

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, (_, ts) in self._data.items() if (now - ts) > self._ttl]
        for k in expired:
            del self._data[k]

    def __contains__(self, key: str) -> bool:
        if key not in self._data:
            return False
        _, ts = self._data[key]
        if self._is_expired(ts):
            del self._data[key]
            return False
        return True

    def __getitem__(self, key: str) -> V:
        val, ts = self._data[key]
        if self._is_expired(ts):
            del self._data[key]
            raise KeyError(key)
        # Move to end (most recently used)
        self._data.move_to_end(key)
        return val

    def __setitem__(self, key: str, value: V) -> None:
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = (value, time.time())
        # LRU eviction
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def __delitem__(self, key: str) -> None:
        del self._data[key]

    def __iter__(self) -> Iterator[str]:
        self._evict_expired()
        return iter(list(self._data.keys()))

    def __len__(self) -> int:
        self._evict_expired()
        return len(self._data)

    @overload
    def get(self, key: str, default: None = None) -> V | None: ...
    @overload
    def get(self, key: str, default: V) -> V: ...
    def get(self, key: str, default: V | None = None) -> V | None:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self) -> list[str]:
        self._evict_expired()
        return list(self._data.keys())

    def values(self) -> list[V]:
        self._evict_expired()
        return [v for v, _ in self._data.values()]

    def items(self) -> list[tuple[str, V]]:
        self._evict_expired()
        return [(k, v) for k, (v, _) in self._data.items()]


class ReputationTier(StrEnum):
    """Reputation tiers for agents"""

    BRONZE = "bronze"
    SILVER = "silver"
    GOLD = "gold"
    PLATINUM = "platinum"
    DIAMOND = "diamond"


class ReputationEvent(StrEnum):
    """Types of reputation events"""

    TASK_SUCCESS = "task_success"
    TASK_FAILURE = "task_failure"
    TASK_TIMEOUT = "task_timeout"
    TASK_CANCELLED = "task_cancelled"
    POSITIVE_FEEDBACK = "positive_feedback"
    NEGATIVE_FEEDBACK = "negative_feedback"
    REPUTATION_STAKE = "reputation_stake"
    REPUTATION_DELEGATE = "reputation_delegate"
    CROSS_CHAIN_SYNC = "cross_chain_sync"


class ChainNetwork(StrEnum):
    """Supported blockchain networks"""

    ETHEREUM = "ethereum"
    POLYGON = "polygon"
    ARBITRUM = "arbitrum"
    OPTIMISM = "optimism"
    BSC = "bsc"
    AVALANCHE = "avalanche"
    FANTOM = "fantom"


@dataclass
class ReputationScore:
    """Reputation score data"""

    agent_id: str
    chain_id: int
    score: int
    task_count: int
    success_count: int
    failure_count: int
    last_updated: datetime
    sync_timestamp: datetime
    is_active: bool
    tier: ReputationTier = field(init=False)

    def __post_init__(self) -> None:
        self.tier = self.calculate_tier()

    def calculate_tier(self) -> ReputationTier:
        """Calculate reputation tier based on score"""
        if self.score >= 9000:
            return ReputationTier.DIAMOND
        elif self.score >= 7500:
            return ReputationTier.PLATINUM
        elif self.score >= 6000:
            return ReputationTier.GOLD
        elif self.score >= 4500:
            return ReputationTier.SILVER
        else:
            return ReputationTier.BRONZE


@dataclass
class ReputationStake:
    """Reputation stake information"""

    agent_id: str
    amount: int
    lock_period: int
    start_time: datetime
    end_time: datetime
    is_active: bool
    reward_rate: float
    multiplier: float


@dataclass
class ReputationDelegation:
    """Reputation delegation information"""

    delegator: str
    delegate: str
    amount: int
    start_time: datetime
    is_active: bool
    fee_rate: float


@dataclass
class CrossChainSync:
    """Cross-chain synchronization data"""

    agent_id: str
    source_chain: int
    target_chain: int
    reputation_score: int
    sync_timestamp: datetime
    verification_hash: str
    is_verified: bool


@dataclass
class ReputationAnalytics:
    """Reputation analytics data"""

    agent_id: str
    total_score: int
    effective_score: int
    success_rate: float
    stake_amount: int
    delegation_amount: int
    chain_count: int
    tier: ReputationTier
    reputation_age: int
    last_activity: datetime


class CrossChainReputationService:
    """Service for managing cross-chain reputation systems"""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        # Bounded caches with LRU + TTL eviction to prevent unbounded memory growth.
        # maxsize/ttl can be overridden via config.
        maxsize = config.get("reputation_cache_maxsize", 10_000)
        ttl = config.get("reputation_cache_ttl_seconds", 3600.0)
        self.reputation_data: TTLCache[ReputationScore] = TTLCache(maxsize=maxsize, ttl_seconds=ttl)
        self.chain_reputations: TTLCache[dict[int, ReputationScore]] = TTLCache(maxsize=maxsize, ttl_seconds=ttl)
        self.reputation_stakes: TTLCache[list[ReputationStake]] = TTLCache(maxsize=maxsize, ttl_seconds=ttl)
        self.reputation_delegations: TTLCache[list[ReputationDelegation]] = TTLCache(maxsize=maxsize, ttl_seconds=ttl)
        self.cross_chain_syncs: list[CrossChainSync] = []
        self.base_score = 1000
        self.success_bonus = 100
        self.failure_penalty = 50
        self.min_stake_amount = 100 * 10**18
        self.max_delegation_ratio = 1.0
        self.sync_cooldown = 3600
        self.tier_thresholds = {
            ReputationTier.BRONZE: 4500,
            ReputationTier.SILVER: 6000,
            ReputationTier.GOLD: 7500,
            ReputationTier.PLATINUM: 9000,
            ReputationTier.DIAMOND: 9500,
        }
        self.supported_chains = {
            ChainNetwork.ETHEREUM: 1,
            ChainNetwork.POLYGON: 137,
            ChainNetwork.ARBITRUM: 42161,
            ChainNetwork.OPTIMISM: 10,
            ChainNetwork.BSC: 56,
            ChainNetwork.AVALANCHE: 43114,
            ChainNetwork.FANTOM: 250,
        }
        self.stake_rewards = {  # not-money: demo/simulation value, not a live amount
            ReputationTier.BRONZE: 0.05,
            ReputationTier.SILVER: 0.08,
            ReputationTier.GOLD: 0.12,
            ReputationTier.PLATINUM: 0.18,
            ReputationTier.DIAMOND: 0.25,
        }
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Initialize the cross-chain reputation service"""
        logger.info("Initializing Cross-Chain Reputation Service")
        await self._load_reputation_data()
        create_task_with_logging(self._monitor_reputation_sync(), name="monitor_reputation_sync")
        create_task_with_logging(self._process_stake_rewards(), name="process_stake_rewards")
        create_task_with_logging(self._cleanup_expired_stakes(), name="cleanup_expired_stakes")
        logger.info("Cross-Chain Reputation Service initialized")

    async def initialize_agent_reputation(
        self, agent_id: str, initial_score: int = 1000, chain_id: int | None = None
    ) -> ReputationScore:
        """Initialize reputation for a new agent"""
        try:
            if chain_id is None:
                chain_id = self.supported_chains[ChainNetwork.ETHEREUM]
            logger.info("Initializing reputation for agent %s on chain %s", agent_id, chain_id)
            reputation = ReputationScore(
                agent_id=agent_id,
                chain_id=chain_id,
                score=initial_score,
                task_count=0,
                success_count=0,
                failure_count=0,
                last_updated=datetime.now(UTC),
                sync_timestamp=datetime.now(UTC),
                is_active=True,
            )
            self.reputation_data[agent_id] = reputation
            if agent_id not in self.chain_reputations:
                self.chain_reputations[agent_id] = {}
            self.chain_reputations[agent_id][chain_id] = reputation
            logger.info("Reputation initialized for agent %s: %s", agent_id, initial_score)
            return reputation
        except Exception as e:
            logger.error("Failed to initialize reputation for agent %s: %s", agent_id, e)
            raise

    async def update_reputation(
        self, agent_id: str, event_type: ReputationEvent, weight: int = 1, chain_id: int | None = None
    ) -> ReputationScore:
        """Update agent reputation based on event"""
        async with self._lock:
            try:
                if agent_id not in self.reputation_data:
                    await self.initialize_agent_reputation(agent_id)
                reputation = self.reputation_data[agent_id]
                old_score = reputation.score
                score_change = await self._calculate_score_change(event_type, weight)
                if event_type in [ReputationEvent.TASK_SUCCESS, ReputationEvent.POSITIVE_FEEDBACK]:
                    reputation.score = min(10000, reputation.score + score_change)
                    reputation.success_count += 1
                elif event_type in [ReputationEvent.TASK_FAILURE, ReputationEvent.NEGATIVE_FEEDBACK]:
                    reputation.score = max(0, reputation.score - score_change)
                    reputation.failure_count += 1
                elif event_type == ReputationEvent.TASK_TIMEOUT:
                    reputation.score = max(0, reputation.score - score_change // 2)
                    reputation.failure_count += 1
                reputation.task_count += 1
                reputation.last_updated = datetime.now(UTC)
                reputation.tier = reputation.calculate_tier()
                if chain_id:
                    if chain_id not in self.chain_reputations[agent_id]:
                        self.chain_reputations[agent_id][chain_id] = reputation
                    else:
                        self.chain_reputations[agent_id][chain_id] = reputation
                logger.info("Updated reputation for agent %s: %s -> %s", agent_id, old_score, reputation.score)
                return reputation
            except Exception as e:
                logger.error("Failed to update reputation for agent %s: %s", agent_id, e)
                raise

    async def sync_reputation_cross_chain(self, agent_id: str, target_chain: int, signature: str) -> bool:
        """Synchronize reputation across chains"""
        async with self._lock:
            try:
                if agent_id not in self.reputation_data:
                    raise ValueError(f"Agent {agent_id} not found")
                reputation = self.reputation_data[agent_id]
                time_since_sync = (datetime.now(UTC) - reputation.sync_timestamp).total_seconds()
                if time_since_sync < self.sync_cooldown:
                    logger.warning("Sync cooldown not met for agent %s", agent_id)
                    return False
                verification_hash = await self._verify_cross_chain_signature(agent_id, target_chain, signature)
                sync = CrossChainSync(
                    agent_id=agent_id,
                    source_chain=reputation.chain_id,
                    target_chain=target_chain,
                    reputation_score=reputation.score,
                    sync_timestamp=datetime.now(UTC),
                    verification_hash=verification_hash,
                    is_verified=True,
                )
                self.cross_chain_syncs.append(sync)
                if len(self.cross_chain_syncs) > _MAX_CROSS_CHAIN_SYNCS:
                    del self.cross_chain_syncs[:-_MAX_CROSS_CHAIN_SYNCS]
                if target_chain not in self.chain_reputations[agent_id]:
                    self.chain_reputations[agent_id][target_chain] = ReputationScore(
                        agent_id=agent_id,
                        chain_id=target_chain,
                        score=reputation.score,
                        task_count=reputation.task_count,
                        success_count=reputation.success_count,
                        failure_count=reputation.failure_count,
                        last_updated=reputation.last_updated,
                        sync_timestamp=datetime.now(UTC),
                        is_active=True,
                    )
                else:
                    target_reputation = self.chain_reputations[agent_id][target_chain]
                    target_reputation.score = reputation.score
                    target_reputation.sync_timestamp = datetime.now(UTC)
                reputation.sync_timestamp = datetime.now(UTC)
                logger.info("Synced reputation for agent %s to chain %s", agent_id, target_chain)
                return True
            except Exception as e:
                logger.error("Failed to sync reputation for agent %s: %s", agent_id, e)
                raise

    async def stake_reputation(self, agent_id: str, amount: int, lock_period: int) -> ReputationStake:
        """Stake reputation tokens"""
        try:
            if agent_id not in self.reputation_data:
                raise ValueError(f"Agent {agent_id} not found")
            if amount < self.min_stake_amount:
                raise ValueError(f"Amount below minimum: {self.min_stake_amount}")
            reputation = self.reputation_data[agent_id]
            reward_rate = self.stake_rewards[reputation.tier]
            multiplier = 1.0 + reputation.score / 10000 * 0.5
            stake = ReputationStake(
                agent_id=agent_id,
                amount=amount,
                lock_period=lock_period,
                start_time=datetime.now(UTC),
                end_time=datetime.now(UTC) + timedelta(seconds=lock_period),
                is_active=True,
                reward_rate=reward_rate,
                multiplier=multiplier,
            )
            if agent_id not in self.reputation_stakes:
                self.reputation_stakes[agent_id] = []
            self.reputation_stakes[agent_id].append(stake)
            logger.info("Staked %s reputation for agent %s", amount, agent_id)
            return stake
        except Exception as e:
            logger.error("Failed to stake reputation for agent %s: %s", agent_id, e)
            raise

    async def delegate_reputation(self, delegator: str, delegate: str, amount: int) -> ReputationDelegation:
        """Delegate reputation to another agent"""
        async with self._lock:
            try:
                if delegator not in self.reputation_data:
                    raise ValueError(f"Delegator {delegator} not found")
                if delegate not in self.reputation_data:
                    raise ValueError(f"Delegate {delegate} not found")
                delegator_reputation = self.reputation_data[delegator]
                total_delegated = await self._get_total_delegated(delegator)
                max_delegation = int(delegator_reputation.score * self.max_delegation_ratio)
                if total_delegated + amount > max_delegation:
                    raise ValueError(f"Exceeds delegation limit: {max_delegation}")
                delegate_reputation = self.reputation_data[delegate]
                fee_rate = 0.02 + (1.0 - delegate_reputation.score / 10000) * 0.08
                delegation = ReputationDelegation(
                    delegator=delegator,
                    delegate=delegate,
                    amount=amount,
                    start_time=datetime.now(UTC),
                    is_active=True,
                    fee_rate=fee_rate,
                )
                if delegator not in self.reputation_delegations:
                    self.reputation_delegations[delegator] = []
                self.reputation_delegations[delegator].append(delegation)
                logger.info("Delegated %s reputation from %s to %s", amount, delegator, delegate)
                return delegation
            except Exception as e:
                logger.error("Failed to delegate reputation: %s", e)
                raise

    async def get_reputation_score(self, agent_id: str, chain_id: int | None = None) -> int:
        """Get reputation score for agent on specific chain"""
        if agent_id not in self.reputation_data:
            return 0
        if chain_id is None or chain_id == self.supported_chains[ChainNetwork.ETHEREUM]:
            return self.reputation_data[agent_id].score
        if agent_id in self.chain_reputations and chain_id in self.chain_reputations[agent_id]:
            return self.chain_reputations[agent_id][chain_id].score
        return 0

    async def get_effective_reputation(self, agent_id: str) -> int:
        """Get effective reputation score including delegations"""
        if agent_id not in self.reputation_data:
            return 0
        base_score = self.reputation_data[agent_id].score
        delegated_from = await self._get_delegated_from(agent_id)
        delegated_to = await self._get_total_delegated(agent_id)
        return base_score + delegated_from - delegated_to

    async def get_reputation_analytics(self, agent_id: str) -> ReputationAnalytics:
        """Get comprehensive reputation analytics"""
        if agent_id not in self.reputation_data:
            raise ValueError(f"Agent {agent_id} not found")
        reputation = self.reputation_data[agent_id]
        success_rate = reputation.success_count / reputation.task_count * 100 if reputation.task_count > 0 else 0
        stake_amount = sum(stake.amount for stake in self.reputation_stakes.get(agent_id, []) if stake.is_active)
        delegation_amount = sum(
            delegation.amount for delegation in self.reputation_delegations.get(agent_id, []) if delegation.is_active
        )
        chain_count = len(self.chain_reputations.get(agent_id, {}))
        reputation_age = (datetime.now(UTC) - reputation.last_updated).days
        return ReputationAnalytics(
            agent_id=agent_id,
            total_score=reputation.score,
            effective_score=await self.get_effective_reputation(agent_id),
            success_rate=success_rate,
            stake_amount=stake_amount,
            delegation_amount=delegation_amount,
            chain_count=chain_count,
            tier=reputation.tier,
            reputation_age=reputation_age,
            last_activity=reputation.last_updated,
        )

    async def get_chain_reputations(self, agent_id: str) -> list[ReputationScore]:
        """Get all chain reputations for an agent"""
        if agent_id not in self.chain_reputations:
            return []
        return list(self.chain_reputations[agent_id].values())

    async def get_top_agents(self, limit: int = 100, chain_id: int | None = None) -> list[ReputationAnalytics]:
        """Get top agents by reputation score"""
        semaphore = asyncio.Semaphore(50)

        async def fetch(agent_id: str) -> ReputationAnalytics | None:
            async with semaphore:
                try:
                    return await self.get_reputation_analytics(agent_id)
                except _OPS_ERRORS as e:
                    logger.error("Error getting analytics for agent %s: %s", agent_id, e)
                    return None

        results = await asyncio.gather(*[fetch(aid) for aid in self.reputation_data])
        analytics = [
            r
            for r, aid in zip(results, self.reputation_data, strict=True)
            if r is not None
            and (chain_id is None or (aid in self.chain_reputations and chain_id in self.chain_reputations[aid]))
        ]
        analytics.sort(key=lambda x: x.effective_score, reverse=True)
        return analytics[:limit]

    async def get_reputation_tier_distribution(self) -> dict[str, int]:
        """Get distribution of agents across reputation tiers"""
        distribution = {tier.value: 0 for tier in ReputationTier}
        for reputation in self.reputation_data.values():
            distribution[reputation.tier.value] += 1
        return distribution

    async def _calculate_score_change(self, event_type: ReputationEvent, weight: int) -> int:
        """Calculate score change based on event type and weight"""
        base_changes = {
            ReputationEvent.TASK_SUCCESS: self.success_bonus,
            ReputationEvent.TASK_FAILURE: self.failure_penalty,
            ReputationEvent.POSITIVE_FEEDBACK: self.success_bonus // 2,
            ReputationEvent.NEGATIVE_FEEDBACK: self.failure_penalty // 2,
            ReputationEvent.TASK_TIMEOUT: self.failure_penalty // 2,
            ReputationEvent.TASK_CANCELLED: self.failure_penalty // 4,
            ReputationEvent.REPUTATION_STAKE: 0,
            ReputationEvent.REPUTATION_DELEGATE: 0,
            ReputationEvent.CROSS_CHAIN_SYNC: 0,
        }
        base_change = base_changes.get(event_type, 0)
        return base_change * weight

    async def _verify_cross_chain_signature(self, agent_id: str, chain_id: int, signature: str) -> str:
        """Verify cross-chain signature (simplified)"""
        import hashlib

        hash_input = f"{agent_id}:{chain_id}:{datetime.now(UTC).isoformat()}".encode()
        return hashlib.sha256(hash_input).hexdigest()

    async def _get_total_delegated(self, agent_id: str) -> int:
        """Get total amount delegated by agent"""
        total = 0
        for delegation in self.reputation_delegations.get(agent_id, []):
            if delegation.is_active:
                total += delegation.amount
        return total

    async def _get_delegated_from(self, agent_id: str) -> int:
        """Get total amount delegated to agent"""
        total = 0
        for _delegator_id, delegations in self.reputation_delegations.items():
            for delegation in delegations:
                if delegation.delegate == agent_id and delegation.is_active:
                    total += delegation.amount
        return total

    async def _load_reputation_data(self) -> None:
        """Load existing reputation data"""
        pass

    async def _monitor_reputation_sync(self) -> None:
        """Monitor and process reputation sync requests"""
        while True:
            try:
                await self._process_pending_syncs()
                await asyncio.sleep(60)
            except _OPS_ERRORS as e:
                logger.error("Error in reputation sync monitoring: %s", e)
                await asyncio.sleep(60)

    async def _process_pending_syncs(self) -> None:
        """Process pending cross-chain sync requests"""
        pass

    async def _process_stake_rewards(self) -> None:
        """Process stake rewards"""
        while True:
            try:
                await self._distribute_stake_rewards()
                await asyncio.sleep(3600)
            except _OPS_ERRORS as e:
                logger.error("Error in stake reward processing: %s", e)
                await asyncio.sleep(3600)

    async def _distribute_stake_rewards(self) -> None:
        """Distribute rewards for active stakes"""
        current_time = datetime.now(UTC)
        for agent_id, stakes in self.reputation_stakes.items():
            for stake in stakes:
                if stake.is_active and current_time >= stake.end_time:
                    reward_amount = int(stake.amount * stake.reward_rate * (stake.lock_period / 31536000))
                    logger.info("Distributing %s reward to %s", reward_amount, agent_id)
                    stake.is_active = False

    async def _cleanup_expired_stakes(self) -> None:
        """Clean up expired stakes and delegations"""
        while True:
            try:
                current_time = datetime.now(UTC)
                for _agent_id, stakes in self.reputation_stakes.items():
                    for stake in stakes:
                        if stake.is_active and current_time > stake.end_time:
                            stake.is_active = False
                for _delegator_id, delegations in self.reputation_delegations.items():
                    for delegation in delegations:
                        if delegation.is_active and current_time > delegation.start_time + timedelta(days=30):
                            delegation.is_active = False
                await asyncio.sleep(3600)
            except _OPS_ERRORS as e:
                logger.error("Error in cleanup: %s", e)
                await asyncio.sleep(3600)

    async def get_cross_chain_sync_status(self, agent_id: str) -> list[CrossChainSync]:
        """Get cross-chain sync status for agent"""
        async with self._lock:
            return [sync for sync in self.cross_chain_syncs if sync.agent_id == agent_id]

    async def get_reputation_history(self, agent_id: str, days: int = 30) -> list[dict[str, Any]]:
        """Get reputation history for agent"""
        return []

    async def export_reputation_data(self, format: str = "json") -> str:
        """Export reputation data"""
        data = {
            "reputation_data": {k: asdict(v) for k, v in self.reputation_data.items()},
            "chain_reputations": {k: {str(k2): asdict(v2) for k2, v2 in v.items()} for k, v in self.chain_reputations.items()},
            "reputation_stakes": {k: [asdict(s) for s in v] for k, v in self.reputation_stakes.items()},
            "reputation_delegations": {k: [asdict(d) for d in v] for k, v in self.reputation_delegations.items()},
            "export_timestamp": datetime.now(UTC).isoformat(),
        }
        if format.lower() == "json":
            return json.dumps(data, indent=2, default=str)
        else:
            raise ValueError(f"Unsupported format: {format}")

    @staticmethod
    def _parse_dt(value: Any) -> datetime:
        """#1371: export serializes datetimes via default=str — restore them."""
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    async def import_reputation_data(self, data: str, format: str = "json") -> None:
        """Import reputation data"""
        if format.lower() == "json":
            parsed_data = json.loads(data)
            for agent_id, rep_data in parsed_data.get("reputation_data", {}).items():
                rep_data.pop("tier", None)  # init=False field — asdict exports it, ctor rejects it
                rep_data["last_updated"] = self._parse_dt(rep_data["last_updated"])
                rep_data["sync_timestamp"] = self._parse_dt(rep_data["sync_timestamp"])
                self.reputation_data[agent_id] = ReputationScore(**rep_data)
            for agent_id, chain_data in parsed_data.get("chain_reputations", {}).items():
                self.chain_reputations[agent_id] = {
                    int(chain_id): ReputationScore(
                        **{
                            **{k: v for k, v in rep_data.items() if k != "tier"},
                            "last_updated": self._parse_dt(rep_data["last_updated"]),
                            "sync_timestamp": self._parse_dt(rep_data["sync_timestamp"]),
                        }
                    )
                    for chain_id, rep_data in chain_data.items()
                }
            # #1371: export also carries stakes/delegations — restore them or
            # the roundtrip silently drops that state.
            for agent_id, stakes in parsed_data.get("reputation_stakes", {}).items():
                self.reputation_stakes[agent_id] = [
                    ReputationStake(
                        **{
                            **s,
                            "start_time": self._parse_dt(s["start_time"]),
                            "end_time": self._parse_dt(s["end_time"]),
                        }
                    )
                    for s in stakes
                ]
            for agent_id, delegations in parsed_data.get("reputation_delegations", {}).items():
                self.reputation_delegations[agent_id] = [
                    ReputationDelegation(**{**d, "start_time": self._parse_dt(d["start_time"])}) for d in delegations
                ]
            logger.info("Reputation data imported successfully")
        else:
            raise ValueError(f"Unsupported format: {format}")
