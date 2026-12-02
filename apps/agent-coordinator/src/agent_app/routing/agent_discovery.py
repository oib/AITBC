"""
Agent Discovery and Registration System for AITBC Agent Coordination
"""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

redis_client: Any = None
try:
    import redis.asyncio as redis

    redis_client = redis
except ImportError:
    pass

logger = get_logger(__name__)

# Expected failure surface for the best-effort registry/discovery handlers
# below: filesystem/OS and asyncio transport errors, JSON and data-shape
# decode (ValueError/TypeError/KeyError/AttributeError), lazy imports, and
# redis driver errors when the optional client is installed. Genuine
# BaseExceptions (incl. asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS_BASE = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ImportError,
    RuntimeError,
)
_OPS_ERRORS: tuple[type[Exception], ...] = _OPS_ERRORS_BASE

_ops_error_types_cache: tuple[type[Exception], ...] | None = None


def _ops_error_types() -> tuple[type[Exception], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the registry lazy-imports the optional client) —
    resolving the type here keeps the redis-py stack out of this module's
    import graph (#3884). Import failure degrades to the base tuple.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (RedisError,)
    return _ops_error_types_cache


#: Bounds for ``discover_agents`` — the query dict comes from an untrusted
#: POST body, so an absent ``limit`` must not mean "return every agent" and a
#: supplied one must not be able to ask for the whole registry (#1512).
_DISCOVER_DEFAULT_LIMIT = 100
_DISCOVER_MAX_LIMIT = 500

#: Filter keys allowed in a discovery query — used to bound the INFO log so a
#: multi-MB untrusted body cannot be written to the journal (#3485).
_DISCOVERY_QUERY_KEYS = (
    "agent_type",
    "status",
    "capabilities",
    "services",
    "tags",
    "chain_id",
    "island_id",
    "min_health_score",
    "limit",
)


def _validate_collection_filters(query: dict[str, Any]) -> None:
    """capabilities/services/tags must be lists of strings — a bare string is
    iterable, so ``set("gpu")`` used to match agents holding the
    single-letter capabilities "g", "p" and "u"."""
    for key in ("capabilities", "services", "tags"):
        if key not in query:
            continue
        value = query[key]
        if isinstance(value, str) or not isinstance(value, list | tuple | set):
            raise ValueError(f"{key} filter must be a list of strings")
        if not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key} filter must contain only strings")


def _validate_enum_filters(query: dict[str, Any]) -> None:
    for key, enum in (("agent_type", AgentType), ("status", AgentStatus)):
        if key not in query:
            continue
        try:
            enum(query[key])
        except ValueError:
            raise ValueError(f"unknown {key}: {query[key]!r}") from None


def _validate_scalar_filters(query: dict[str, Any]) -> None:
    if "min_health_score" in query:
        score = query["min_health_score"]
        if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
            raise ValueError("min_health_score must be a finite number")
    for key in ("chain_id", "island_id"):
        if key in query and not isinstance(query[key], str):
            raise ValueError(f"{key} filter must be a string")


def _validate_discovery_query(query: dict[str, Any]) -> None:
    """#3485: reject malformed discovery filters with ``ValueError``.

    Called at the top of ``discover_agents`` — *before* its ``_OPS_ERRORS``
    try — so the error propagates to callers that already catch that tuple
    (``find_best_agent``, the load balancer), while routes that want a 422
    validate via their typed models/params first. Without this, a bad
    ``agent_type``/``status`` raised inside ``_filter_candidates`` and the
    broad handler returned ``[]`` — a 200 with an empty list for input that
    was simply wrong; a bare-string ``capabilities`` was iterated
    character-by-character; and a non-numeric ``min_health_score`` raised
    TypeError into the same [] path.
    """
    if not isinstance(query, dict):
        raise ValueError("discovery query must be a dict")
    _validate_collection_filters(query)
    _validate_enum_filters(query)
    _validate_scalar_filters(query)


#: #3423: registry-wide bounds. The HTTP edge caps every registration field
#: (``models.py``); these constants bound the registry itself for non-HTTP
#: callers, the ``load_metrics`` merge, and the Redis reload of records
#: written before the edge bounds existed.
MAX_REGISTRY_AGENTS = 4096
MAX_LOAD_METRIC_KEYS = 32
MAX_LOAD_METRIC_KEY_LEN = 64
MAX_AGENT_RECORD_BYTES = 64 * 1024


def _cap_load_metrics(metrics: dict[str, Any]) -> dict[str, float]:
    """Bound ``load_metrics`` to ``MAX_LOAD_METRIC_KEYS`` finite float
    entries with bounded key length (#3423). Non-conforming entries are
    dropped — the registry stays live rather than rejecting a status
    update wholesale."""
    capped: dict[str, float] = {}
    for key, value in metrics.items():
        if len(capped) >= MAX_LOAD_METRIC_KEYS:
            break
        if not isinstance(key, str) or not key or len(key) > MAX_LOAD_METRIC_KEY_LEN:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        value = float(value)
        if not math.isfinite(value):
            continue
        capped[key] = value
    return capped


def _same_address(a: str, b: str) -> bool:
    """Case-insensitive EVM address comparison (EIP-55-insensitive)."""
    from aitbc.crypto.signature_recovery import canonical_address

    return canonical_address(a) == canonical_address(b)


class AgentStatus(StrEnum):
    """Agent status enumeration"""

    ACTIVE = "active"
    INACTIVE = "inactive"
    BUSY = "busy"
    MAINTENANCE = "maintenance"
    ERROR = "error"


class AgentType(StrEnum):
    """Agent type enumeration"""

    COORDINATOR = "coordinator"
    WORKER = "worker"
    SPECIALIST = "specialist"
    MONITOR = "monitor"
    GATEWAY = "gateway"
    ORCHESTRATOR = "orchestrator"
    INFERENCE = "inference"
    TRAINING = "training"
    PROCESSING = "processing"


@dataclass
class AgentInfo:
    """Agent information structure"""

    agent_id: str
    agent_type: AgentType
    status: AgentStatus
    capabilities: list[str]
    services: list[str]
    endpoints: dict[str, str]
    metadata: dict[str, Any]
    last_heartbeat: datetime
    registration_time: datetime
    load_metrics: dict[str, float] = field(default_factory=dict)
    health_score: float = 1.0
    version: str = "1.0.0"
    tags: set[str] = field(default_factory=set)
    # v0.6.5: chain/island awareness
    chain_id: str = ""
    island_id: str = ""
    # v2.0 phase A: cryptographic binding agent_id -> payout wallet
    # (docs/agent-coordinator/agent-signed-envelopes.md §3). ``registered_proof``
    # keeps the attestation that established the binding for audit.
    identity_address: str | None = None
    registered_proof: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        return {
            "agent_id": self.agent_id,
            "agent_type": self.agent_type.value,
            "status": self.status.value,
            "capabilities": self.capabilities,
            "services": self.services,
            "endpoints": self.endpoints,
            "metadata": self.metadata,
            "last_heartbeat": self.last_heartbeat.isoformat(),
            "registration_time": self.registration_time.isoformat(),
            "load_metrics": self.load_metrics,
            "health_score": self.health_score,
            "version": self.version,
            "tags": list(self.tags),
            "chain_id": self.chain_id,
            "island_id": self.island_id,
            "identity_address": self.identity_address,
            "registered_proof": self.registered_proof,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentInfo:
        """Create from dictionary"""
        data["agent_type"] = AgentType(data["agent_type"])
        data["status"] = AgentStatus(data["status"])
        data["last_heartbeat"] = datetime.fromisoformat(data["last_heartbeat"])
        data["registration_time"] = datetime.fromisoformat(data["registration_time"])
        data["tags"] = set(data.get("tags", []))
        # #3423: records written before the load_metrics bound can carry an
        # unbounded key set — cap on load so a restart cannot resurrect it.
        data["load_metrics"] = _cap_load_metrics(data.get("load_metrics") or {})
        data.setdefault("chain_id", "")
        data.setdefault("island_id", "")
        # Records written before v2.0 phase A predate the identity fields.
        data.setdefault("identity_address", None)
        data.setdefault("registered_proof", None)
        return cls(**data)


class AgentRegistry:
    """Central agent registry for discovery and management"""

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/1",
        cleanup_interval: int | None = None,
        max_heartbeat_age: int | None = None,
        retention_seconds: int | None = None,
    ) -> None:
        self.redis_url = redis_url
        self.redis_client: Any = None
        # `agents` and the three indexes are one consistent unit: an index entry must
        # never outlive its agent. Every mutator awaits Redis partway through, so without
        # this lock a concurrent reader can walk a half-updated index, and two mutators
        # can interleave. load_balancer.py guards its ring the same way.
        self._lock = asyncio.Lock()
        self.agents: dict[str, AgentInfo] = {}
        self.service_index: dict[str, set[str]] = {}
        self.capability_index: dict[str, set[str]] = {}
        self.type_index: dict[AgentType, set[str]] = {}
        self.heartbeat_interval = 30
        # v0.6.5: configurable TTL (was hardcoded 60/120)
        from ..config import settings

        self.cleanup_interval = cleanup_interval if cleanup_interval is not None else settings.agent_cleanup_interval_seconds
        self.max_heartbeat_age = (
            max_heartbeat_age if max_heartbeat_age is not None else settings.agent_heartbeat_timeout_seconds
        )
        # #2367: how long a heartbeat-reaped (INACTIVE) agent's record is kept
        # so its identity binding still resolves for signed ``X-Agent-*``/JWT
        # reads. Discovery and task assignment only select ACTIVE agents, so
        # retention grants read/auth resolution — it cannot hand work to a
        # dead agent — and a heartbeat/status update revives the agent.
        self.retention_seconds = (
            retention_seconds if retention_seconds is not None else settings.agent_registry_retention_seconds
        )
        # The Redis copy must outlive the retention window or a coordinator
        # restart would drop retained agents' bindings before the in-memory
        # cleanup ever saw them. ``agent_ttl`` stays the floor.
        self._redis_record_ttl = timedelta(seconds=max(settings.agent_ttl, self.retention_seconds))

    async def start(self) -> None:
        """Start the registry service"""
        if redis_client is not None:
            self.redis_client = redis_client.from_url(self.redis_url)
        else:
            # redis.asyncio is an optional import — without it the registry
            # still works in memory; every redis touchpoint already guards
            # on ``self.redis_client`` being unset (#3488).
            logger.warning("redis.asyncio unavailable — agent registry running without Redis persistence")
        await self._load_agents_from_redis()
        create_task_with_logging(self._heartbeat_monitor(), name="heartbeat_monitor")
        create_task_with_logging(self._cleanup_inactive_agents(), name="cleanup_inactive_agents")
        logger.info("Agent registry started")

    async def stop(self) -> None:
        """Stop the registry service"""
        if self.redis_client:
            await self.redis_client.aclose()
        logger.info("Agent registry stopped")

    async def register_agent(self, agent_info: AgentInfo) -> bool:
        """Register a new agent.

        The router verifies any identity attestation before calling this; the
        guard under the lock closes the remaining race: once an agent_id is
        bound to an ``identity_address`` a plain re-registration can neither
        clear it (legacy callers keep working, the binding is preserved) nor
        rebind it to a different key — that requires ``update_agent_identity``
        behind the dual-proof rotation endpoint.
        """
        try:
            # #3423: refuse an oversized serialized record before it can sit
            # in memory and Redis for the 7-day retention window.
            if len(json.dumps(agent_info.to_dict())) > MAX_AGENT_RECORD_BYTES:
                logger.error("Refusing oversized agent record for %s", agent_info.agent_id)
                return False
            evicted: list[AgentInfo] = []
            async with self._lock:
                existing = self.agents.get(agent_info.agent_id)
                # #3423: bound total registry size — at capacity, evict the
                # oldest *unbound* records first (they hold no escrow
                # identity); if every record is bound the registration is
                # refused rather than letting the dict grow without limit.
                while existing is None and len(self.agents) >= MAX_REGISTRY_AGENTS:
                    victim = min(
                        (a for a in self.agents.values() if not a.identity_address),
                        key=lambda a: a.registration_time,
                        default=None,
                    )
                    if victim is None:
                        logger.error(
                            "Agent registry at capacity (%s bound records); refusing %s",
                            MAX_REGISTRY_AGENTS,
                            agent_info.agent_id,
                        )
                        return False
                    del self.agents[victim.agent_id]
                    self._remove_from_indexes(victim)
                    await self._remove_agent_from_redis(victim.agent_id)
                    evicted.append(victim)
                    logger.warning("Evicted unbound agent %s to stay under registry cap", victim.agent_id)
                if existing is not None and existing.identity_address:
                    if agent_info.identity_address is None:
                        agent_info.identity_address = existing.identity_address
                        agent_info.registered_proof = existing.registered_proof
                    elif not _same_address(agent_info.identity_address, existing.identity_address):
                        logger.error(
                            "Refusing to rebind identity of agent %s outside the rotation endpoint",
                            agent_info.agent_id,
                        )
                        return False
                # #3474: persist BEFORE committing memory — a failed Redis
                # write used to leave the agent live in memory while the
                # durable copy kept the old state, so a restart resurrected
                # or split the binding. The save runs under the lock so an
                # older snapshot can never land after a newer one.
                await self._save_agent_to_redis(agent_info)
                self.agents[agent_info.agent_id] = agent_info
                self._update_indexes(agent_info)
            for evicted_agent in evicted:
                await self._publish_agent_event("agent_unregistered", evicted_agent)
            await self._publish_agent_event("agent_registered", agent_info)
            logger.info("Agent %s registered successfully", agent_info.agent_id)
            return True
        except _ops_error_types() as e:
            logger.error("Error registering agent %s: %s", agent_info.agent_id, e)
            return False

    async def update_agent_identity(
        self,
        agent_id: str,
        identity_address: str,
        registered_proof: str,
        *,
        expected_old_address: str | None = None,
    ) -> str:
        """Rebind ``agent_id`` to ``identity_address`` after rotation proofs verify.

        The router authenticates the dual-proof scheme (doc §7) before calling
        this; this method only performs the locked swap and persistence.

        ``expected_old_address`` is the compare-and-swap guard (#3011): the
        router resolves ``old_address`` and verifies the proofs *before* the
        nonce await, so a concurrent rotation can commit in between. The
        binding is re-checked under the lock — a stale expected address
        answers ``"conflict"`` without touching registry state. Returns
        ``"updated"``, ``"missing"``, ``"conflict"`` or ``"error"``.
        """
        try:
            async with self._lock:
                agent = self.agents.get(agent_id)
                if agent is None:
                    logger.warning("Agent %s not found for identity update", agent_id)
                    return "missing"
                if expected_old_address is not None and not _same_address(agent.identity_address or "", expected_old_address):
                    logger.warning(
                        "Refusing stale identity rotation for agent %s: binding moved during proof verification",
                        agent_id,
                    )
                    return "conflict"
                # #3474: serialize the post-rotation state, persist it,
                # THEN commit — a failed save leaves memory (and therefore
                # the live binding) untouched, so the router's 500 cannot
                # strand a rotated-in-memory/old-on-disk split.
                updated = replace(agent, identity_address=identity_address, registered_proof=registered_proof)
                await self._save_agent_to_redis(updated)
                agent.identity_address = identity_address
                agent.registered_proof = registered_proof
            logger.info("Agent %s identity rotated to %s", agent_id, identity_address)
            return "updated"
        except _ops_error_types() as e:
            logger.error("Error updating identity for agent %s: %s", agent_id, e)
            return "error"

    async def unregister_agent(self, agent_id: str) -> bool:
        """Unregister an agent"""
        try:
            async with self._lock:
                if agent_id not in self.agents:
                    logger.warning("Agent %s not found for unregistration", agent_id)
                    return False
                agent_info = self.agents[agent_id]
                # #3474: delete the durable record first — a failed Redis
                # delete used to leave the agent gone from memory while the
                # record survived, so a restart resurrected it.
                await self._remove_agent_from_redis(agent_id)
                del self.agents[agent_id]
                self._remove_from_indexes(agent_info)
            await self._publish_agent_event("agent_unregistered", agent_info)
            logger.info("Agent %s unregistered successfully", agent_id)
            return True
        except _ops_error_types() as e:
            logger.error("Error unregistering agent %s: %s", agent_id, e)
            return False

    async def update_agent_status(
        self, agent_id: str, status: AgentStatus, load_metrics: dict[str, float] | None = None
    ) -> bool:
        """Update agent status and metrics"""
        try:
            async with self._lock:
                agent_info = self.agents.get(agent_id)
                if agent_info is None:
                    logger.warning("Agent %s not found for status update", agent_id)
                    return False
                # #3474: build the post-update state, persist it, then commit
                # in place — a failed save leaves memory untouched.
                new_heartbeat = datetime.now(UTC)
                # #3423: a non-empty status update REPLACES load_metrics
                # (bounded) rather than merging — the old merge let every
                # PUT grow the key set without limit. An empty dict keeps the
                # existing metrics: the heartbeat route passes {} and must
                # not wipe the feed on every beat.
                new_metrics = _cap_load_metrics(load_metrics) if load_metrics else agent_info.load_metrics
                candidate = replace(agent_info, status=status, last_heartbeat=new_heartbeat, load_metrics=new_metrics)
                candidate.health_score = self._calculate_health_score(candidate)
                await self._save_agent_to_redis(candidate)
                agent_info.status = status
                agent_info.last_heartbeat = new_heartbeat
                if load_metrics:
                    agent_info.load_metrics = new_metrics
                agent_info.health_score = candidate.health_score
            await self._publish_agent_event("agent_status_updated", agent_info)
            return True
        except _ops_error_types() as e:
            logger.error("Error updating agent status %s: %s", agent_id, e)
            return False

    async def mark_agent_inactive(self, agent_id: str) -> bool:
        """#3484: reaper path — flip status to INACTIVE and recompute health
        WITHOUT stamping ``last_heartbeat``.

        ``update_agent_status`` stamps ``last_heartbeat = now``, which is
        correct for a caller-driven status change but wrong for the
        heartbeat reaper: it restarted the #2367 retention window at reap
        time, made reads report a dead agent as just-seen, and handed
        INACTIVE agents a full-heartbeat health score. Keeping the stale
        heartbeat lets ``_calculate_health_score`` apply the real
        staleness penalty and lets retention measure from the last actual
        heartbeat.
        """
        try:
            async with self._lock:
                agent_info = self.agents.get(agent_id)
                if agent_info is None:
                    logger.warning("Agent %s not found for inactive mark", agent_id)
                    return False
                # #3474: persist the post-update state before committing.
                candidate = replace(agent_info, status=AgentStatus.INACTIVE)
                candidate.health_score = self._calculate_health_score(candidate)
                await self._save_agent_to_redis(candidate)
                agent_info.status = AgentStatus.INACTIVE
                agent_info.health_score = candidate.health_score
            await self._publish_agent_event("agent_status_updated", agent_info)
            return True
        except _ops_error_types() as e:
            logger.error("Error marking agent %s inactive: %s", agent_id, e)
            return False

    @staticmethod
    def _filter_candidates(candidates: list[AgentInfo], query: dict[str, Any]) -> list[AgentInfo]:
        """Narrow the agent snapshot by the discovery query's criteria."""
        if "agent_type" in query:
            agent_type = AgentType(query["agent_type"])
            candidates = [a for a in candidates if a.agent_type == agent_type]
        if "status" in query:
            status = AgentStatus(query["status"])
            candidates = [a for a in candidates if a.status == status]
        if "capabilities" in query:
            required_capabilities = set(query["capabilities"])
            candidates = [a for a in candidates if required_capabilities.issubset(a.capabilities)]
        if "services" in query:
            required_services = set(query["services"])
            candidates = [a for a in candidates if required_services.issubset(a.services)]
        if "tags" in query:
            required_tags = set(query["tags"])
            candidates = [a for a in candidates if required_tags.issubset(a.tags)]
        # v0.6.5: chain/island filters
        if "chain_id" in query:
            chain_id = query["chain_id"]
            candidates = [a for a in candidates if a.chain_id == chain_id]
        if "island_id" in query:
            island_id = query["island_id"]
            candidates = [a for a in candidates if a.island_id == island_id]
        if "min_health_score" in query:
            min_score = query["min_health_score"]
            candidates = [a for a in candidates if a.health_score >= min_score]
        return candidates

    async def discover_agents(self, query: dict[str, Any]) -> list[AgentInfo]:
        """Discover agents based on query criteria"""
        _validate_discovery_query(query)
        results = []
        try:
            # Snapshot under the lock, then filter outside it: the filtering below is
            # pure and does not need to hold the lock, but reading the dict while a
            # mutator is between its own await points can miss or double-count agents.
            async with self._lock:
                candidate_agents = list(self.agents.values())
            # #2367: INACTIVE agents (heartbeat-stale, retained for read auth)
            # are not discovery candidates unless the caller explicitly
            # filters on ``status`` — discovery feeds task assignment,
            # broadcast and agent pickers, all of which require a live agent.
            # An explicit ``{"status": "inactive"}`` query still returns them
            # for ops inspection.
            if "status" not in query:
                candidate_agents = [a for a in candidate_agents if a.status != AgentStatus.INACTIVE]
            candidate_agents = self._filter_candidates(candidate_agents, query)
            results = sorted(candidate_agents, key=lambda a: a.health_score, reverse=True)
            # ``limit`` arrives from an untrusted query dict (POST /agents/discover
            # takes the body verbatim): absent meant "return every agent", a
            # non-int crashed into the broad except and silently emptied the
            # result, and nothing capped the size (#1512). Clamp to a sane
            # default/ceiling instead.
            raw_limit = query.get("limit")
            try:
                limit = int(raw_limit) if raw_limit is not None else _DISCOVER_DEFAULT_LIMIT
            except (TypeError, ValueError):
                limit = _DISCOVER_DEFAULT_LIMIT
            limit = max(1, min(limit, _DISCOVER_MAX_LIMIT))
            results = results[:limit]
            # #3485: log only which allowlisted filters were present — the
            # raw query is caller-controlled and can be up to the body cap.
            present_filters = [key for key in _DISCOVERY_QUERY_KEYS if key in query]
            logger.info("Discovered %s agents (filters: %s)", len(results), present_filters)
            return results
        except _ops_error_types() as e:
            logger.error("Error discovering agents: %s", e)
            return []

    def get_agent_by_id(self, agent_id: str) -> AgentInfo | None:
        """Get agent information by ID"""
        return self.agents.get(agent_id)

    async def _agents_from_index(
        self,
        index: dict[Any, set[str]],
        key: Any,
        *,
        status: AgentStatus | None = None,
        limit: int = _DISCOVER_DEFAULT_LIMIT,
    ) -> list[AgentInfo]:
        """Snapshot an index lookup under the registry lock (#3448).

        These feeds select agents for callers the same way ``discover_agents``
        does, so they share its contract: INACTIVE (heartbeat-reaped, retained
        only for read auth) agents are excluded unless a ``status`` is
        explicitly requested, and the result is sorted by health and clamped
        to the discovery bounds. Reading the index sets and ``self.agents``
        without the lock let a sync handler iterate a registry the event loop
        was mutating.
        """
        async with self._lock:
            agent_ids = index.get(key, set())
            snapshot = [self.agents[agent_id] for agent_id in agent_ids if agent_id in self.agents]
        if status is None:
            snapshot = [a for a in snapshot if a.status != AgentStatus.INACTIVE]
        else:
            snapshot = [a for a in snapshot if a.status == status]
        snapshot.sort(key=lambda a: a.health_score, reverse=True)
        return snapshot[: max(1, min(limit, _DISCOVER_MAX_LIMIT))]

    async def get_agents_by_service(
        self, service: str, *, status: AgentStatus | None = None, limit: int = _DISCOVER_DEFAULT_LIMIT
    ) -> list[AgentInfo]:
        """Get agents that provide a specific service"""
        return await self._agents_from_index(self.service_index, service, status=status, limit=limit)

    async def get_agents_by_capability(
        self, capability: str, *, status: AgentStatus | None = None, limit: int = _DISCOVER_DEFAULT_LIMIT
    ) -> list[AgentInfo]:
        """Get agents that have a specific capability"""
        return await self._agents_from_index(self.capability_index, capability, status=status, limit=limit)

    async def get_agents_by_type(
        self, agent_type: AgentType, *, status: AgentStatus | None = None, limit: int = _DISCOVER_DEFAULT_LIMIT
    ) -> list[AgentInfo]:
        """Get agents of a specific type"""
        return await self._agents_from_index(self.type_index, agent_type, status=status, limit=limit)

    def get_registry_stats(self) -> dict[str, Any]:
        """Get registry statistics"""
        total_agents = len(self.agents)
        status_counts: dict[str, int] = {}
        type_counts: dict[str, int] = {}
        for agent_info in self.agents.values():
            status = agent_info.status.value
            status_counts[status] = status_counts.get(status, 0) + 1
            agent_type = agent_info.agent_type.value
            type_counts[agent_type] = type_counts.get(agent_type, 0) + 1
        return {
            "total_agents": total_agents,
            "status_counts": status_counts,
            "type_counts": type_counts,
            "service_count": len(self.service_index),
            "capability_count": len(self.capability_index),
        }

    def _update_indexes(self, agent_info: AgentInfo) -> None:
        """Update search indexes"""
        for service in agent_info.services:
            if service not in self.service_index:
                self.service_index[service] = set()
            self.service_index[service].add(agent_info.agent_id)
        for capability in agent_info.capabilities:
            if capability not in self.capability_index:
                self.capability_index[capability] = set()
            self.capability_index[capability].add(agent_info.agent_id)
        if agent_info.agent_type not in self.type_index:
            self.type_index[agent_info.agent_type] = set()
        self.type_index[agent_info.agent_type].add(agent_info.agent_id)

    def _remove_from_indexes(self, agent_info: AgentInfo) -> None:
        """Remove agent from search indexes"""
        for service in agent_info.services:
            if service in self.service_index:
                self.service_index[service].discard(agent_info.agent_id)
                if not self.service_index[service]:
                    del self.service_index[service]
        for capability in agent_info.capabilities:
            if capability in self.capability_index:
                self.capability_index[capability].discard(agent_info.agent_id)
                if not self.capability_index[capability]:
                    del self.capability_index[capability]
        if agent_info.agent_type in self.type_index:
            self.type_index[agent_info.agent_type].discard(agent_info.agent_id)
            if not self.type_index[agent_info.agent_type]:
                del self.type_index[agent_info.agent_type]

    def _calculate_health_score(self, agent_info: AgentInfo) -> float:
        """Calculate agent health score"""
        base_score = 1.0
        if agent_info.load_metrics:
            avg_load = sum(agent_info.load_metrics.values()) / len(agent_info.load_metrics)
            if avg_load > 0.8:
                base_score -= 0.3
            elif avg_load > 0.6:
                base_score -= 0.1
        if agent_info.status == AgentStatus.ERROR:
            base_score -= 0.5
        elif agent_info.status == AgentStatus.MAINTENANCE:
            base_score -= 0.2
        elif agent_info.status == AgentStatus.BUSY:
            base_score -= 0.1
        heartbeat_age = (datetime.now(UTC) - agent_info.last_heartbeat).total_seconds()
        if heartbeat_age > self.max_heartbeat_age:
            base_score -= 0.5
        elif heartbeat_age > self.max_heartbeat_age / 2:
            base_score -= 0.2
        return max(0.0, min(1.0, base_score))

    async def _save_agent_to_redis(self, agent_info: AgentInfo) -> None:
        """Save agent information to Redis"""
        if not self.redis_client:
            return
        key = f"agent:{agent_info.agent_id}"
        # getattr fallback: tests drive this method on a bare namespace.
        ttl = getattr(self, "_redis_record_ttl", None) or timedelta(hours=24)
        await self.redis_client.set(key, json.dumps(agent_info.to_dict()), ex=ttl)

    async def _remove_agent_from_redis(self, agent_id: str) -> None:
        """Remove agent from Redis"""
        if not self.redis_client:
            return
        key = f"agent:{agent_id}"
        await self.redis_client.delete(key)

    async def _load_agents_from_redis(self) -> None:
        """Load agents from Redis"""
        if not self.redis_client:
            return
        try:
            load_time = datetime.now(UTC)
            # SCAN iteration instead of KEYS: KEYS blocks the whole Redis
            # server for the duration of the scan (#1530).
            keys = [key async for key in self.redis_client.scan_iter("agent:*")]
            for key in keys:
                try:
                    data = await self.redis_client.get(key)
                    # #3423: skip records too large to be legitimate — they
                    # may predate the registration bounds and would otherwise
                    # be parsed into memory wholesale at every startup.
                    if data is not None and len(data) > MAX_AGENT_RECORD_BYTES:
                        logger.warning("Skipping oversized agent record in Redis: %s", key)
                        continue
                    parsed = json.loads(data) if data else None
                    if not isinstance(parsed, dict):
                        # Other subsystems share the agent: prefix (e.g. nonce
                        # dedup keys holding "1"); they are not agent records.
                        logger.debug("Skipping non-agent-record key in Redis scan: %s", key)
                        continue
                    agent_info = AgentInfo.from_dict(parsed)
                    # #3484: a record whose heartbeat is already stale at load
                    # is dead — mark it INACTIVE now instead of leaving it
                    # assignable for up to heartbeat_interval until the first
                    # monitor pass. last_heartbeat stays the real one, so
                    # retention still measures from the last actual beat.
                    if (
                        agent_info.status != AgentStatus.INACTIVE
                        and (load_time - agent_info.last_heartbeat).total_seconds() > self.max_heartbeat_age
                    ):
                        agent_info.status = AgentStatus.INACTIVE
                        agent_info.health_score = self._calculate_health_score(agent_info)
                        await self._save_agent_to_redis(agent_info)
                    self.agents[agent_info.agent_id] = agent_info
                    self._update_indexes(agent_info)
                except _ops_error_types():
                    # One bad key must not abort the whole load; log the key
                    # name only, never the value.
                    logger.debug("Skipping unreadable agent key in Redis scan: %s", key, exc_info=True)
            logger.info("Loaded %s agents from Redis", len(self.agents))
        except _ops_error_types() as e:
            logger.error("Error loading agents from Redis: %s", e)

    async def _publish_agent_event(self, event_type: str, agent_info: AgentInfo) -> None:
        """Publish agent event to Redis"""
        if not self.redis_client:
            return
        event = {"event_type": event_type, "timestamp": datetime.now(UTC).isoformat(), "agent_info": agent_info.to_dict()}
        await self.redis_client.publish("agent_events", json.dumps(event))

    async def _heartbeat_monitor(self) -> None:
        """Monitor agent heartbeats"""
        while True:
            try:
                await asyncio.sleep(self.heartbeat_interval)
                now = datetime.now(UTC)
                for agent_id, agent_info in list(self.agents.items()):
                    heartbeat_age = (now - agent_info.last_heartbeat).total_seconds()
                    if heartbeat_age > self.max_heartbeat_age:
                        if agent_info.status != AgentStatus.INACTIVE:
                            # #3484: mark_agent_inactive keeps the stale
                            # last_heartbeat — update_agent_status would
                            # stamp now() and restart retention at reap time.
                            await self.mark_agent_inactive(agent_id)
                            logger.warning("Agent %s marked as inactive due to old heartbeat", agent_id)
            except _ops_error_types() as e:
                logger.error("Error in heartbeat monitor: %s", e)
                await asyncio.sleep(5)

    async def _cleanup_inactive_agents(self) -> None:
        """Periodically unregister agents past the retention window"""
        while True:
            try:
                await asyncio.sleep(self.cleanup_interval)
                await self._retire_expired_agents()
            except _ops_error_types() as e:
                logger.error("Error in cleanup task: %s", e)
                await asyncio.sleep(5)

    async def _retire_expired_agents(self) -> None:
        """Unregister INACTIVE agents whose retention window has elapsed (#2367).

        INACTIVE agents inside ``retention_seconds`` are kept on purpose:
        their record — including the ``identity_address`` binding — is what
        lets signed ``X-Agent-*`` headers and agent JWTs keep resolving for
        read endpoints after the agent stops heartbeating. Retained agents
        stay out of discovery (``discover_agents`` drops INACTIVE unless a
        status filter asks for them) and out of task assignment, which only
        selects ``AgentStatus.ACTIVE``; a heartbeat or status update revives
        them to ACTIVE before this sweep would ever see them again.
        """
        now = datetime.now(UTC)
        retention = timedelta(seconds=self.retention_seconds)
        for agent_id, agent_info in list(self.agents.items()):
            if agent_info.status == AgentStatus.INACTIVE and now - agent_info.last_heartbeat > retention:
                await self.unregister_agent(agent_id)
                logger.info("Removed inactive agent %s after retention window", agent_id)


def create_agent_info(
    agent_id: str,
    agent_type: str,
    capabilities: list[str],
    services: list[str],
    endpoints: dict[str, str],
    chain_id: str = "",
    island_id: str = "",
    identity_address: str | None = None,
    registered_proof: str | None = None,
) -> AgentInfo:
    """Create agent information"""
    return AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType(agent_type),
        status=AgentStatus.ACTIVE,
        capabilities=capabilities,
        services=services,
        endpoints=endpoints,
        metadata={},
        last_heartbeat=datetime.now(UTC),
        registration_time=datetime.now(UTC),
        chain_id=chain_id,
        island_id=island_id,
        identity_address=identity_address,
        registered_proof=registered_proof,
    )
