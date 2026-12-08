"""
Load Balancer for Agent Distribution and Task Assignment
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import statistics
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.network.url_safety import avalidate_fleet_outbound_url

from ..protocols.communication import AgentMessage
from aitbc.async_tasks import create_task_with_logging

from ..config import settings as _settings
from ..protocols.message_types import create_task_message
from .agent_discovery import AgentRegistry, AgentStatus

if TYPE_CHECKING:
    from ..storage.assignment_store import TaskAssignmentStore

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
try:
    import httpx

    _OPS_ERRORS = _OPS_ERRORS + (httpx.HTTPError,)
except ImportError:
    pass

# Durable-store failure surface for the assignment write-through paths:
# everything in _OPS_ERRORS plus DBAPI/SQLAlchemy errors from aitbc.db.
_STORE_ERRORS: tuple[type[Exception], ...] = _OPS_ERRORS + (sqlite3.Error, SQLAlchemyError)

#: ``task_data`` keys that identify the caller/workflow for sticky routing —
#: the first present wins. Callers wanting stickiness should set one of these
#: (``affinity_key`` is the documented generic).
_AFFINITY_KEYS = ("affinity_key", "routing_key", "sticky_key", "buyer_id", "client_id", "user_id", "session_id")

#: Chunk size for the size-capped task-delivery response read (#3470).
_DELIVERY_READ_CHUNK = 8192

#: Per-task volatile fields excluded from the fallback routing-key hash —
#: the old code hashed the whole ``task_data`` including the unique
#: ``task_id``, so the same logical task never routed to the same agent
#: twice (#3482).
_VOLATILE_TASK_KEYS = frozenset({"task_id", "taskId", "id", "timestamp", "created_at", "nonce", "request_id"})

#: #3471: a failed task delivery re-assigns to a different agent at most
#: this many times per task — bounded so a fleet of dead agents cannot
#: spin the distributor forever.
_MAX_SEND_ATTEMPTS = 3
#: #3471: consecutive send failures that bench an agent from eligibility,
#: and how long the bench lasts. The cooldown self-heals agents whose
#: endpoint recovers; a permanently dead agent simply re-fails into it.
_SEND_FAILURE_LIMIT = 3
_SEND_FAILURE_COOLDOWN_SECONDS = 300.0


def _routing_key(task_data: dict[str, Any]) -> str:
    """Stable routing key for CONSISTENT_HASH (#3482).

    Explicit affinity fields win; otherwise hash ``task_data`` minus the
    volatile per-task ids, so a retry of the same logical task still sticks
    while genuinely different payloads spread across the agent set.
    """
    for key in _AFFINITY_KEYS:
        value = task_data.get(key)
        if isinstance(value, str) and value:
            return f"{key}:{value}"
    stable = {k: v for k, v in task_data.items() if k not in _VOLATILE_TASK_KEYS}
    digest = hashlib.sha256(json.dumps(stable, sort_keys=True, default=str).encode()).hexdigest()
    return f"payload:{digest[:32]}"


def _same_address(a: str, b: str) -> bool:
    """Case-insensitive address compare; unparseable input never matches."""
    from aitbc.crypto.signature_recovery import canonical_address

    try:
        return canonical_address(a) == canonical_address(b)
    # a non-address payee must not match any binding
    except Exception:  # noqa: BLE001
        return False


def _usage_fraction(value: Any) -> float:
    """#3483/#4225: clamp a canonical-unit usage value to a ``[0, 1]`` fraction.

    The ``load_metrics`` contract for ``cpu_usage``/``memory_usage`` is a
    fraction in ``[0, 1]`` — values at or below 1.0 are ALWAYS fractions;
    magnitude is never used to guess a percent spelling because ``0.5`` is
    genuinely ambiguous (50 % loaded vs 0.5 % loaded) and guessing it
    inverts RESOURCE_BASED ranking for sub-1 % reporters. Percent
    spellings belong in the explicit ``*_pct`` keys — see
    :func:`_reported_usage_fraction`. The single retained tolerance: a
    value above 1.0 cannot be a valid fraction, so it is read as percent
    for backward compatibility with pre-#4225 reporters.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number > 1.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def _reported_usage_fraction(reported: dict[str, Any], key: str) -> float:
    """#4225: resolve one usage metric honoring its declared unit.

    ``key`` (``cpu_usage``/``memory_usage``) carries the documented
    fraction unit; ``key + "_pct"`` carries the same metric as a percent
    in ``[0, 100]`` — the explicit unit field that makes a sub-1 % report
    unambiguous. The canonical key wins when both are present.
    """
    if key in reported:
        return _usage_fraction(reported[key])
    raw = reported.get(f"{key}_pct")
    if raw is None:
        return 0.0
    try:
        return max(0.0, min(1.0, float(raw) / 100.0))
    except (TypeError, ValueError):
        return 0.0


class LoadBalancingStrategy(StrEnum):
    """Load balancing strategies"""

    ROUND_ROBIN = "round_robin"
    LEAST_CONNECTIONS = "least_connections"
    LEAST_RESPONSE_TIME = "least_response_time"
    WEIGHTED_ROUND_ROBIN = "weighted_round_robin"
    RESOURCE_BASED = "resource_based"
    CAPABILITY_BASED = "capability_based"
    PREDICTIVE = "predictive"
    CONSISTENT_HASH = "consistent_hash"


class TaskPriority(StrEnum):
    """Task priority levels"""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"
    URGENT = "urgent"


@dataclass
class LoadMetrics:
    """Agent load metrics.

    #3483: ``cpu_usage``/``memory_usage`` are fractions in ``[0, 1]`` — the
    same unit ``_update_performance_score`` always assumed. ``_sync_agent_metrics``
    normalizes agent-reported values (fraction or percent) into this unit.
    """

    cpu_usage: float = 0.0
    memory_usage: float = 0.0
    active_connections: int = 0
    pending_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    avg_response_time: float = 0.0
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_usage": self.cpu_usage,
            "memory_usage": self.memory_usage,
            "active_connections": self.active_connections,
            "pending_tasks": self.pending_tasks,
            "completed_tasks": self.completed_tasks,
            "failed_tasks": self.failed_tasks,
            "avg_response_time": self.avg_response_time,
            "last_updated": self.last_updated.isoformat(),
        }


@dataclass
class TaskAssignment:
    """Task assignment record"""

    task_id: str
    agent_id: str
    assigned_at: datetime
    completed_at: datetime | None = None
    status: str = "pending"
    response_time: float | None = None
    success: bool = False
    error_message: str | None = None
    # #3473: caller identity that owns this task_id (unpaid-submit path);
    # None for balancer-direct assignments and pre-#3473 rows.
    submitter: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "assigned_at": self.assigned_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "status": self.status,
            "response_time": self.response_time,
            "success": self.success,
            "error_message": self.error_message,
            "submitter": self.submitter,
        }


@dataclass
class AgentWeight:
    """Agent weight for load balancing"""

    agent_id: str
    weight: float = 1.0
    capacity: int = 100
    performance_score: float = 1.0
    reliability_score: float = 1.0
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))


class LoadBalancer:
    """Advanced load balancer for agent distribution"""

    def __init__(self, registry: AgentRegistry, assignment_store: TaskAssignmentStore | None = None) -> None:
        self.registry = registry
        # #2163: optional durable backend for task_assignments (same
        # write-through-cache convention as PaymentEscrow's EscrowStore).
        # When wired, every mutation is persisted and pending rows are
        # rehydrated here so a restart cannot strand escrowed tasks.
        self._assignment_store = assignment_store
        self.strategy = LoadBalancingStrategy.LEAST_CONNECTIONS
        self.agent_weights: dict[str, AgentWeight] = {}
        self.agent_metrics: dict[str, LoadMetrics] = {}
        self.task_assignments: dict[str, TaskAssignment] = {}
        self.assignment_history: deque[Any] = deque(maxlen=1000)
        self.round_robin_index = 0
        self.prediction_models: dict[str, Any] = {}
        self.total_assignments = 0
        self.successful_assignments = 0
        self.failed_assignments = 0
        # #1749: bound the assignment map — it previously grew forever.
        # Only terminal (non-pending) records are evicted; pending ones are
        # capped indirectly by per-agent capacity and are failed by
        # expire_stale_assignments() instead.
        self._max_assignments = 10_000
        self._assignment_timeout_seconds = 3600.0
        self._lock = asyncio.Lock()
        # #3471: agent_id -> (consecutive send-failure streak, monotonic ts
        # of the last failure). Feeds eligibility so an agent whose
        # endpoint keeps failing deliveries loses its selection lead
        # instead of re-winning every task at pending_tasks == 0.
        self._send_failures: dict[str, tuple[int, float]] = {}
        if assignment_store is not None:
            self._load_assignments_from_store()

    def _load_assignments_from_store(self) -> None:
        """Rehydrate persisted assignments at construction (write-through cache).

        Mirrors ``PaymentEscrow``'s store reload: a store failure degrades to
        an empty view rather than refusing to start — the error is loud in
        the logs and in-flight chain state is unaffected. Rehydrated pending
        rows also rebuild their ``pending_tasks`` count so per-agent capacity
        accounting survives the restart too.
        """
        store = self._assignment_store
        if store is None:
            return
        try:
            for persisted in store.load_all():
                self.task_assignments[persisted.task_id] = persisted
                if persisted.status == "pending":
                    metrics = self.agent_metrics.setdefault(persisted.agent_id, LoadMetrics())
                    metrics.pending_tasks += 1
        except _STORE_ERRORS as e:
            logger.error("Failed to load persisted task assignments: %s", e)
        else:
            if self.task_assignments:
                logger.info("Reloaded %d persisted task assignment(s)", len(self.task_assignments))
                self._evict_terminal_assignments()

    def _persist_assignment(self, assignment: TaskAssignment) -> None:
        """Write ``assignment`` through to the store (best effort).

        A store failure is logged but never raised: the in-memory record —
        which the completion endpoints and sweeper act on — is already
        updated, so raising would only mislead the caller into retrying a
        settled transition (#2163, same rationale as ``PaymentEscrow._persist``).
        """
        if self._assignment_store is None:
            return
        try:
            self._assignment_store.save(assignment)
        except _STORE_ERRORS as e:
            logger.error("Failed to persist task assignment %s: %s", assignment.task_id, e)

    def _delete_assignment(self, task_id: str) -> None:
        """Drop ``task_id`` from the store after in-memory eviction (best effort)."""
        if self._assignment_store is None:
            return
        try:
            self._assignment_store.delete(task_id)
        except _STORE_ERRORS as e:
            logger.error("Failed to delete persisted task assignment %s: %s", task_id, e)

    def set_strategy(self, strategy: LoadBalancingStrategy) -> None:
        """Set load balancing strategy"""
        self.strategy = strategy
        logger.info("Load balancing strategy changed to: %s", strategy.value)

    def set_agent_weight(self, agent_id: str, weight: float, capacity: int = 100) -> None:
        """Set agent weight and capacity"""
        self.agent_weights[agent_id] = AgentWeight(agent_id=agent_id, weight=weight, capacity=capacity)
        logger.info("Set weight for agent %s: %s, capacity: %s", agent_id, weight, capacity)

    def update_agent_metrics(self, agent_id: str, metrics: LoadMetrics) -> None:
        """Update agent load metrics"""
        self.agent_metrics[agent_id] = metrics
        self.agent_metrics[agent_id].last_updated = datetime.now(UTC)
        self._update_performance_score(agent_id, metrics)

    def _update_performance_score(self, agent_id: str, metrics: LoadMetrics) -> None:
        """Update agent performance score based on metrics"""
        if agent_id not in self.agent_weights:
            self.agent_weights[agent_id] = AgentWeight(agent_id=agent_id)
        weight = self.agent_weights[agent_id]
        performance_factors = []
        cpu_factor = max(0.0, 1.0 - metrics.cpu_usage)
        performance_factors.append(cpu_factor)
        memory_factor = max(0.0, 1.0 - metrics.memory_usage)
        performance_factors.append(memory_factor)
        if metrics.avg_response_time > 0:
            response_factor = max(0.0, 1.0 - metrics.avg_response_time / 10.0)
            performance_factors.append(response_factor)
        total_tasks = metrics.completed_tasks + metrics.failed_tasks
        if total_tasks > 0:
            success_rate = metrics.completed_tasks / total_tasks
            performance_factors.append(success_rate)
        if performance_factors:
            weight.performance_score = statistics.mean(performance_factors)
        if total_tasks > 10:
            weight.reliability_score = success_rate

    async def assign_task(
        self,
        task_data: dict[str, Any],
        requirements: dict[str, Any] | None = None,
        chain_id: str | None = None,
        exclude_agents: set[str] | None = None,
        submitter: str | None = None,
        payout_agent: str | None = None,
    ) -> str | None:
        """Assign task to best available agent.

        ``exclude_agents`` (#3471) removes agents that already failed this
        task's delivery from the candidate set, so a retry cannot re-pick
        the agent that just failed the send. ``payout_agent`` (#3475) is
        the escrow payee wallet — together with ``task_data.to_agent`` it
        hard-pins the assignment to the hired provider.

        #3473: idempotent per ``task_id`` — a replay while the assignment
        is still pending returns the live assignee instead of minting a
        second record (which used to leak the overwritten agent's
        ``pending_tasks`` slot forever). A terminal record may be replaced:
        its slot was already released by complete/fail/expire, so counters
        stay consistent. ``submitter`` records the caller identity that
        owns the task_id for the unpaid-submit ownership check.
        """
        async with self._lock:
            try:
                # #1749: correlate the assignment with the caller-visible
                # task_id (the id the escrow layer and /tasks/{id}/complete
                # key on) so the completion endpoints can find it. The id is
                # written back into task_data so the distributor and the
                # agent-facing task message carry the same identifier.
                caller_task_id = task_data.get("task_id")
                task_id = str(caller_task_id) if caller_task_id else str(uuid.uuid4())
                task_data["task_id"] = task_id
                existing = self.task_assignments.get(task_id)
                if existing is not None and existing.status == "pending":
                    if submitter and existing.submitter and submitter != existing.submitter:
                        logger.warning(
                            "Refusing task_id %s reuse: submitter %s does not own pending assignment",
                            task_id,
                            submitter,
                        )
                        return None
                    logger.info(
                        "Task %s already has a pending assignment to %s — reusing (#3473)",
                        task_id,
                        existing.agent_id,
                    )
                    return existing.agent_id
                eligible_agents = await self._find_eligible_agents(
                    task_data, requirements, chain_id=chain_id, exclude_agents=exclude_agents
                )
                eligible_agents = self._apply_hire_pin(eligible_agents, task_data, payout_agent)
                if not eligible_agents:
                    logger.warning("No eligible agents found for task assignment")
                    return None
                selected_agent = self._select_agent(eligible_agents, task_data)
                if not selected_agent:
                    logger.warning("No agent selected for task assignment")
                    return None
                assignment = TaskAssignment(
                    task_id=task_id,
                    agent_id=selected_agent,
                    assigned_at=datetime.now(UTC),
                    submitter=submitter,
                )
                self.task_assignments[task_id] = assignment
                self._persist_assignment(assignment)
                self.assignment_history.append(assignment)
                self._evict_terminal_assignments()
                self.total_assignments += 1
                if selected_agent not in self.agent_metrics:
                    self.agent_metrics[selected_agent] = LoadMetrics()
                self.agent_metrics[selected_agent].pending_tasks += 1
                logger.info("Task %s assigned to agent %s", task_id, selected_agent)
                return selected_agent
            except _OPS_ERRORS as e:
                logger.error("Error assigning task: %s", e)
                self.failed_assignments += 1
                return None

    def complete_task(
        self, task_id: str, success: bool, response_time: float | None = None, error_message: str | None = None
    ) -> None:
        """Mark task as completed"""
        try:
            if task_id not in self.task_assignments:
                logger.warning("Task assignment %s not found", task_id)
                return
            assignment = self.task_assignments[task_id]
            if assignment.status != "pending":
                # #3477: only a pending assignment may settle — a late
                # duplicate report must not re-decrement pending_tasks
                # or double-count completed/failed (e.g. an escrow that
                # outlived the 1 h assignment timeout).
                return
            assignment.completed_at = datetime.now(UTC)
            # #3483: no caller passes response_time — measure the real
            # assign→report round-trip so avg_response_time (and therefore
            # LEAST_RESPONSE_TIME) reflects delivery instead of staying 0.
            if response_time is None:
                response_time = (assignment.completed_at - assignment.assigned_at).total_seconds()
            # #1749: a failed task is not "completed" — keep real states so
            # stats and any future reaper can tell them apart.
            assignment.status = "completed" if success else "failed"
            assignment.success = success
            assignment.response_time = response_time
            assignment.error_message = error_message
            agent_id = assignment.agent_id
            if agent_id in self.agent_metrics:
                metrics = self.agent_metrics[agent_id]
                metrics.pending_tasks = max(0, metrics.pending_tasks - 1)
                if success:
                    metrics.completed_tasks += 1
                    self.successful_assignments += 1
                else:
                    metrics.failed_tasks += 1
                    self.failed_assignments += 1
                if response_time:
                    total_completed = metrics.completed_tasks + metrics.failed_tasks
                    if total_completed > 0:
                        metrics.avg_response_time = (
                            metrics.avg_response_time * (total_completed - 1) + response_time
                        ) / total_completed
            self._persist_assignment(assignment)
            logger.info("Task %s completed by agent %s, success: %s", task_id, assignment.agent_id, success)
        except _OPS_ERRORS as e:
            logger.error("Error completing task %s: %s", task_id, e)

    def fail_task(self, task_id: str, error_message: str | None = None) -> None:
        """Mark an assignment failed (send error, agent report, expiry)."""
        self.complete_task(task_id, success=False, error_message=error_message)

    def record_send_failure(self, agent_id: str) -> None:
        """Count a task-delivery failure against ``agent_id`` (#3471).

        ``pending_tasks`` is decremented back by ``fail_task``, so without
        this an agent whose endpoint is dead re-wins every later selection
        at load 0. The streak benches the agent from eligibility once it
        reaches ``_SEND_FAILURE_LIMIT``; ``_send_failure_active`` applies
        the cooldown so a recovered endpoint gets another chance.
        """
        streak, _ = self._send_failures.get(agent_id, (0, 0.0))
        self._send_failures[agent_id] = (streak + 1, time.monotonic())

    def record_send_success(self, agent_id: str) -> None:
        """Clear ``agent_id``'s consecutive delivery-failure streak (#3471)."""
        self._send_failures.pop(agent_id, None)

    def _send_failure_active(self, agent_id: str) -> bool:
        """True while ``agent_id`` is benched for repeated send failures."""
        entry = self._send_failures.get(agent_id)
        if entry is None or entry[0] < _SEND_FAILURE_LIMIT:
            return False
        return (time.monotonic() - entry[1]) < _SEND_FAILURE_COOLDOWN_SECONDS

    def get_assignment(self, task_id: str) -> TaskAssignment | None:
        """Return the pending-or-terminal assignment record for ``task_id``."""
        return self.task_assignments.get(task_id)

    def expire_stale_assignments(self, max_age_seconds: float | None = None) -> list[str]:
        """Fail pending assignments older than the timeout; return their ids.

        #1749: assignments had no reaper — an agent that never reported left
        ``pending_tasks`` elevated forever, eventually exhausting capacity.
        """
        expired = self._expire_stale_assignments(max_age_seconds)
        for assignment in expired:
            self._persist_assignment(assignment)
        return [assignment.task_id for assignment in expired]

    def expire_stale_assignments_deferred(
        self, max_age_seconds: float | None = None
    ) -> tuple[list[str], list[TaskAssignment]]:
        """#3467: like ``expire_stale_assignments`` but leaves the store writes
        to the caller — the lifespan sweep runs the scan on the event loop
        (balancer state must not mutate off-loop, #3477) and hands the
        returned records to ``persist_assignments`` inside ``to_thread``.
        """
        expired = self._expire_stale_assignments(max_age_seconds)
        return [assignment.task_id for assignment in expired], expired

    def persist_assignments(self, assignments: list[TaskAssignment]) -> None:
        """Best-effort store writes for assignments already marked terminal."""
        for assignment in assignments:
            self._persist_assignment(assignment)

    def _expire_stale_assignments(self, max_age_seconds: float | None = None) -> list[TaskAssignment]:
        """Mark stale pending assignments terminal; return them unpersisted.

        Mutates only in-memory balancer state, so it is safe to call on the
        event loop; callers needing the SQLite writes go through
        ``_persist_assignment``/``persist_assignments`` (optionally off-loop).
        """
        timeout = self._assignment_timeout_seconds if max_age_seconds is None else max_age_seconds
        now = datetime.now(UTC)
        expired: list[TaskAssignment] = []
        for task_id, assignment in list(self.task_assignments.items()):
            if assignment.status != "pending":
                continue
            age = (now - assignment.assigned_at).total_seconds()
            if age <= timeout:
                continue
            assignment.completed_at = now
            assignment.status = "timeout"
            assignment.error_message = assignment.error_message or f"no result within {timeout:.0f}s"
            agent_id = assignment.agent_id
            metrics = self.agent_metrics.get(agent_id)
            if metrics is not None:
                metrics.pending_tasks = max(0, metrics.pending_tasks - 1)
                metrics.failed_tasks += 1
            self.failed_assignments += 1
            expired.append(assignment)
            logger.warning("Task assignment %s timed out waiting for agent %s", task_id, agent_id)
        return expired

    def _evict_terminal_assignments(self) -> None:
        """Drop oldest terminal records when the map exceeds its bound.

        Pending assignments are never evicted here — evicting one would
        orphan its ``pending_tasks`` count (``complete_task`` could no
        longer find it to decrement). Stale pendings are failed by
        ``expire_stale_assignments`` and become evictable.
        """
        if len(self.task_assignments) <= self._max_assignments:
            return
        terminal = sorted(
            (a for a in self.task_assignments.values() if a.status != "pending"),
            key=lambda a: a.assigned_at,
        )
        excess = len(self.task_assignments) - self._max_assignments
        for assignment in terminal[: max(0, min(excess, len(terminal)))]:
            self.task_assignments.pop(assignment.task_id, None)
            self._delete_assignment(assignment.task_id)

    def _apply_hire_pin(self, eligible_agents: list[str], task_data: dict[str, Any], payout_agent: str | None) -> list[str]:
        """#3475: a hire names its provider — pin routing to it.

        ``task_data.to_agent`` is the provider's registry id and
        ``payout_agent`` the escrow payee wallet. Either, when present, is a
        hard filter: the task may only go to an agent that is the named
        provider AND (when a payee is known) cryptographically bound to
        that wallet via ``identity_address``. Routing a hire to any other
        registrant leaks the buyer's ``task_data`` (payload CID, buyer
        agent, model) to an agent that can never be paid — fail the
        assignment instead.
        """
        pinned = task_data.get("to_agent")
        if not pinned and not payout_agent:
            return eligible_agents
        kept: list[str] = []
        for agent_id in eligible_agents:
            if pinned and agent_id != str(pinned):
                continue
            if payout_agent:
                info = self.registry.get_agent_by_id(agent_id)
                identity = info.identity_address if info else None
                if not identity or not _same_address(identity, payout_agent):
                    continue
            kept.append(agent_id)
        if len(kept) != len(eligible_agents):
            logger.info(
                "Hire pin filtered %s eligible agents to %s (to_agent=%s, payout_agent=%s)",
                len(eligible_agents),
                kept,
                pinned,
                payout_agent,
            )
        return kept

    @staticmethod
    def _build_discovery_query(requirements: dict[str, Any] | None, chain_id: str | None) -> dict[str, Any]:
        """Build the registry discovery query for a task's requirements."""
        query: dict[str, Any] = {"status": AgentStatus.ACTIVE}
        if requirements:
            for key in ("agent_type", "capabilities", "services", "min_health_score"):
                if key in requirements:
                    query[key] = requirements[key]
        # v0.6.5: filter by chain_id if provided (agents on the same chain)
        if chain_id:
            query["chain_id"] = chain_id
        return query

    def _is_agent_eligible(self, agent_id: str) -> bool:
        """Load/capacity check for one discovered agent."""
        logger.debug("Checking agent %s for eligibility", agent_id)
        if self._send_failure_active(agent_id):
            logger.debug("Agent %s benched: consecutive task-delivery failures (#3471)", agent_id)
            return False
        if agent_id in self.agent_weights:
            weight = self.agent_weights[agent_id]
            current_load = self._get_agent_load(agent_id)
            logger.debug("Agent %s: in agent_weights, load=%s, capacity=%s", agent_id, current_load, weight.capacity)
            return current_load < weight.capacity
        metrics = self.agent_metrics.get(agent_id, LoadMetrics())
        logger.debug("Agent %s: not in agent_weights, pending_tasks=%s", agent_id, metrics.pending_tasks)
        return metrics.pending_tasks < 100

    def _sync_agent_metrics(self, agents: list[Any]) -> None:
        """#3483: feed host metrics from the registry — the one store agents
        actually write (``PUT /agents/{id}/status`` → ``load_metrics``) — and
        prune ``agent_metrics`` for agents that are no longer registered so
        ``active_agents`` stops over-reporting.

        The balancer keeps ownership of the task counters
        (pending/completed/failed) and ``avg_response_time``; only the
        host-resource fields are synced. Values are normalized to the
        ``[0, 1]`` fraction unit via ``_reported_usage_fraction`` (#4225).
        """
        registered = set(self.registry.agents)
        for stale_id in [agent_id for agent_id in self.agent_metrics if agent_id not in registered]:
            del self.agent_metrics[stale_id]
        for stale_id in [agent_id for agent_id in self._send_failures if agent_id not in registered]:
            del self._send_failures[stale_id]
        now = datetime.now(UTC)
        for agent_info in agents:
            reported = agent_info.load_metrics or {}
            metrics = self.agent_metrics.setdefault(agent_info.agent_id, LoadMetrics())
            metrics.cpu_usage = _reported_usage_fraction(reported, "cpu_usage")
            metrics.memory_usage = _reported_usage_fraction(reported, "memory_usage")
            metrics.last_updated = now

    async def _find_eligible_agents(
        self,
        task_data: dict[str, Any],
        requirements: dict[str, Any] | None = None,
        chain_id: str | None = None,
        exclude_agents: set[str] | None = None,
    ) -> list[str]:
        """Find eligible agents for task"""
        logger.debug("_find_eligible_agents() called")
        try:
            query = self._build_discovery_query(requirements, chain_id)
            agents = await self.registry.discover_agents(query)
            self._sync_agent_metrics(agents)
            logger.debug("Found %s agents from registry with query %s", len(agents), query)
            # #3471: eligibility requires a deliverable http endpoint —
            # task delivery is an HTTP POST to /tasks/execute, so an agent
            # without one can only ever win the assignment and then fail
            # the send (CLI/SDK registrations carry empty endpoints).
            excluded = exclude_agents or set()
            eligible_agents = [
                agent.agent_id
                for agent in agents
                if agent.endpoints.get("http") and agent.agent_id not in excluded and self._is_agent_eligible(agent.agent_id)
            ]
            logger.debug("Eligible agents after filtering: %s", eligible_agents)
            logger.debug("Returning %s eligible agents", len(eligible_agents))
            return eligible_agents
        except _OPS_ERRORS as e:
            logger.error("Error finding eligible agents: %s", e)
            return []

    def _get_agent_load(self, agent_id: str) -> int:
        """Get current load for agent"""
        metrics = self.agent_metrics.get(agent_id, LoadMetrics())
        return metrics.active_connections + metrics.pending_tasks

    def _select_agent(self, eligible_agents: list[str], task_data: dict[str, Any]) -> str | None:
        """Select best agent based on current strategy"""
        if not eligible_agents:
            return None
        logger.debug("_select_agent called with %s eligible agents: %s", len(eligible_agents), eligible_agents)
        if self.strategy == LoadBalancingStrategy.ROUND_ROBIN:
            selection = self._round_robin_selection(eligible_agents)
            logger.debug("Round robin selected: %s", selection)
            return selection
        elif self.strategy == LoadBalancingStrategy.LEAST_CONNECTIONS:
            selection = self._least_connections_selection(eligible_agents)
            logger.debug("Least connections selected: %s", selection)
            return selection
        elif self.strategy == LoadBalancingStrategy.LEAST_RESPONSE_TIME:
            return self._least_response_time_selection(eligible_agents)
        elif self.strategy == LoadBalancingStrategy.WEIGHTED_ROUND_ROBIN:
            return self._weighted_round_robin_selection(eligible_agents)
        elif self.strategy == LoadBalancingStrategy.RESOURCE_BASED:
            return self._resource_based_selection(eligible_agents)
        elif self.strategy == LoadBalancingStrategy.CAPABILITY_BASED:
            return self._capability_based_selection(eligible_agents, task_data)
        elif self.strategy == LoadBalancingStrategy.PREDICTIVE:
            return self._predictive_selection(eligible_agents, task_data)
        elif self.strategy == LoadBalancingStrategy.CONSISTENT_HASH:
            return self._consistent_hash_selection(eligible_agents, task_data)

        # All enum members are handled above; mypy knows this is unreachable.
        return None  # type: ignore[unreachable]

    def _round_robin_selection(self, agents: list[str]) -> str:
        """Round-robin agent selection"""
        agent = agents[self.round_robin_index % len(agents)]
        self.round_robin_index += 1
        return agent

    def _least_connections_selection(self, agents: list[str]) -> str:
        """Select agent with least connections"""
        min_connections = float("inf")
        selected_agent = None
        for agent_id in agents:
            metrics = self.agent_metrics.get(agent_id, LoadMetrics())
            connections = metrics.pending_tasks
            if connections < min_connections:
                min_connections = connections
                selected_agent = agent_id
        return selected_agent or agents[0]

    def _least_response_time_selection(self, agents: list[str]) -> str:
        """Select agent with least average response time"""
        min_response_time = float("inf")
        selected_agent = None
        for agent_id in agents:
            metrics = self.agent_metrics.get(agent_id, LoadMetrics())
            response_time = metrics.avg_response_time
            if response_time < min_response_time:
                min_response_time = response_time
                selected_agent = agent_id
        return selected_agent or agents[0]

    def _weighted_round_robin_selection(self, agents: list[str]) -> str:
        """Weighted round-robin selection"""
        total_weight = 0.0
        for agent_id in agents:
            weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
            total_weight += weight.weight
        if total_weight == 0:
            return agents[0]
        current_weight = self.round_robin_index % total_weight
        accumulated_weight = 0.0
        for agent_id in agents:
            weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
            accumulated_weight += weight.weight
            if current_weight < accumulated_weight:
                self.round_robin_index += 1
                return agent_id
        return agents[0]

    def _resource_based_selection(self, agents: list[str]) -> str:
        """Resource-based selection considering CPU and memory"""
        best_score = -1.0
        selected_agent = None
        for agent_id in agents:
            metrics = self.agent_metrics.get(agent_id, LoadMetrics())
            # #3483: cpu/memory are [0, 1] fractions — the same unit
            # _update_performance_score uses (previously this read them as
            # percentages while the score path read fractions).
            cpu_avail = max(0.0, 1.0 - metrics.cpu_usage)
            memory_avail = max(0.0, 1.0 - metrics.memory_usage)
            resource_score = (cpu_avail + memory_avail) / 2
            weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
            final_score = resource_score * weight.performance_score
            if final_score > best_score:
                best_score = final_score
                selected_agent = agent_id
        return selected_agent or agents[0]

    def _capability_based_selection(self, agents: list[str], task_data: dict[str, Any]) -> str:
        """Capability-based selection considering task requirements"""
        required_capabilities = task_data.get("required_capabilities", [])
        if not required_capabilities:
            return agents[0]
        best_score = -1.0
        selected_agent = None
        for agent_id in agents:
            agent_info = self.registry.agents.get(agent_id)
            if not agent_info:
                continue
            agent_capabilities = set(agent_info.capabilities)
            required_set = set(required_capabilities)
            if required_set.issubset(agent_capabilities):
                capability_score = 1.0
            else:
                intersection = required_set.intersection(agent_capabilities)
                capability_score = len(intersection) / len(required_set)
            weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
            final_score = capability_score * weight.performance_score
            if final_score > best_score:
                best_score = final_score
                selected_agent = agent_id
        return selected_agent or agents[0]

    def _predictive_selection(self, agents: list[str], task_data: dict[str, Any]) -> str:
        """Predictive selection using historical performance"""
        task_type = task_data.get("task_type", "unknown")
        best_score = -1.0
        selected_agent = None
        for agent_id in agents:
            score = self._calculate_predicted_score(agent_id, task_type)
            if score > best_score:
                best_score = score
                selected_agent = agent_id
        return selected_agent or agents[0]

    def _calculate_predicted_score(self, agent_id: str, task_type: str) -> float:
        """Calculate predicted performance score for agent"""
        weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
        base_score = (weight.performance_score + weight.reliability_score) / 2
        recent_assignments = [a for a in self.assignment_history if a.agent_id == agent_id][-10:]
        if recent_assignments:
            success_rate = sum(1 for a in recent_assignments if a.success) / len(recent_assignments)
            base_score = base_score * 0.7 + success_rate * 0.3
        return base_score

    def _consistent_hash_selection(self, agents: list[str], task_data: dict[str, Any]) -> str | None:
        """#3482: rendezvous (highest-random-weight) hashing over the CURRENT
        eligible list on every call — no stored ring.

        The old ring was built once from the first call's eligible agents and
        picks were never re-checked against the current list, so newly
        registered agents never got work while unregistered, INACTIVE,
        wrong-chain or over-capacity agents kept being chosen (and the send
        then failed or delivered to a dead agent). Recomputing per call is
        O(N) hashes instead of sorting 100×N ring keys, and the pick is
        always a member of ``agents``.
        """
        if not agents:
            return None
        routing_key = _routing_key(task_data)
        best_agent: str | None = None
        best_hash = -1
        for agent_id in agents:
            value = int(hashlib.sha256(f"{routing_key}:{agent_id}".encode()).hexdigest(), 16)
            if value > best_hash:
                best_hash = value
                best_agent = agent_id
        return best_agent

    def get_load_balancing_stats(self) -> dict[str, Any]:
        """Get load balancing statistics"""
        return {
            "strategy": self.strategy.value,
            "total_assignments": self.total_assignments,
            "successful_assignments": self.successful_assignments,
            "failed_assignments": self.failed_assignments,
            "success_rate": self.successful_assignments / max(1, self.total_assignments),
            "active_agents": len(self.agent_metrics),
            "agent_weights": len(self.agent_weights),
            "avg_agent_load": statistics.mean([self._get_agent_load(a) for a in self.agent_metrics])
            if self.agent_metrics
            else 0,
        }

    def get_agent_stats(self, agent_id: str) -> dict[str, Any] | None:
        """Get detailed statistics for a specific agent"""
        if agent_id not in self.agent_metrics:
            return None
        metrics = self.agent_metrics[agent_id]
        weight = self.agent_weights.get(agent_id, AgentWeight(agent_id=agent_id))
        recent_assignments = [a for a in self.assignment_history if a.agent_id == agent_id][-10:]
        return {
            "agent_id": agent_id,
            "metrics": metrics.to_dict(),
            "weight": {
                "weight": weight.weight,
                "capacity": weight.capacity,
                "performance_score": weight.performance_score,
                "reliability_score": weight.reliability_score,
            },
            "recent_assignments": [a.to_dict() for a in recent_assignments],
            "current_load": self._get_agent_load(agent_id),
        }


class TaskDistributor:
    """Task distributor with advanced load balancing"""

    def __init__(
        self,
        load_balancer: LoadBalancer,
        payment_escrow: Any = None,
        *,
        queue_max_depth: int | None = None,
        delivery_concurrency: int | None = None,
        delivery_timeout: float | None = None,
        delivery_max_response_bytes: int | None = None,
    ) -> None:
        from ..config import settings as _settings

        self.load_balancer = load_balancer
        # #3027: optional PaymentEscrow — when wired, each created assignment
        # tombstones the task's escrow rows (``was_distributed_at``) so the
        # orphan-escrow sweeper's distributed-check survives the balancer's
        # bounded assignment map evicting the record. The lifespan sets this
        # after construction: escrow init runs later than the distributor.
        self.payment_escrow = payment_escrow
        # #3470: every queue and every in-flight delivery is bounded — an
        # unbounded queue is unbounded memory, and an unbounded serial loop
        # lets one self-registered agent stall distribution for all buyers.
        self._queue_max_depth = queue_max_depth if queue_max_depth is not None else _settings.task_queue_max_depth
        self._delivery_timeout = delivery_timeout if delivery_timeout is not None else _settings.task_delivery_timeout_seconds
        self._delivery_max_response_bytes = (
            delivery_max_response_bytes
            if delivery_max_response_bytes is not None
            else _settings.task_delivery_max_response_bytes
        )
        self._delivery_slots = asyncio.Semaphore(
            delivery_concurrency if delivery_concurrency is not None else _settings.task_distribution_concurrency
        )
        self._inflight_workers: set[asyncio.Task[None]] = set()
        self.task_queue: asyncio.Queue[Any] = asyncio.Queue()
        self.priority_queues: dict[TaskPriority, asyncio.Queue[Any]] = {
            priority: asyncio.Queue(maxsize=self._queue_max_depth)
            for priority in (
                TaskPriority.URGENT,
                TaskPriority.CRITICAL,
                TaskPriority.HIGH,
                TaskPriority.NORMAL,
                TaskPriority.LOW,
            )
        }
        # AUDIT-RETRY (#1576): submit_task signals this event so the
        # distribution loop sleeps while all queues are empty instead of
        # polling five queues at ~100 Hz.
        self._work_event = asyncio.Event()
        self.distribution_stats = {
            "tasks_distributed": 0,
            "tasks_completed": 0,
            "tasks_failed": 0,
            "tasks_rejected_queue_full": 0,
            "avg_distribution_time": 0.0,
        }

    async def submit_task(
        self,
        task_data: dict[str, Any],
        priority: TaskPriority = TaskPriority.NORMAL,
        requirements: dict[str, Any] | None = None,
        chain_id: str | None = None,
        submitter: str | None = None,
        payout_agent: str | None = None,
        on_distribution_failed: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Submit task for distribution.

        Returns ``False`` when the priority queue is at its bound (#3470) —
        the caller must refuse the submission (and refund any escrow)
        rather than silently drop the task. ``submitter`` is the caller
        identity recorded on the assignment for the #3473 ownership check;
        ``payout_agent`` is the #3475 escrow payee forwarded to assignment.
        ``on_distribution_failed`` (#3384) is awaited once when the queued
        task can never be delivered — no eligible agent or every send
        attempt failed — so the submitter can refund a locked escrow
        instead of stranding buyer funds until the timeout sweep.
        """
        task_info = {
            "task_data": task_data,
            "priority": priority,
            "requirements": requirements,
            "chain_id": chain_id,
            "submitter": submitter,
            "payout_agent": payout_agent,
            "submitted_at": datetime.now(UTC),
            "on_distribution_failed": on_distribution_failed,
        }
        try:
            self.priority_queues[priority].put_nowait(task_info)
        except asyncio.QueueFull:
            self.distribution_stats["tasks_rejected_queue_full"] += 1
            logger.warning(
                "Rejecting task submission: %s queue full at %d entries (#3470)",
                priority.value,
                self._queue_max_depth,
            )
            return False
        # asyncio.Event.set() is synchronous
        self._work_event.set()  # ratchet: unawaited-async
        logger.info("Task submitted with priority %s", priority.value)
        return True

    async def start_distribution(self) -> None:
        """Start task distribution loop"""
        logger.info("Task distribution loop started")
        while True:
            try:
                task_info = None
                for priority in [
                    TaskPriority.URGENT,
                    TaskPriority.CRITICAL,
                    TaskPriority.HIGH,
                    TaskPriority.NORMAL,
                    TaskPriority.LOW,
                ]:
                    queue = self.priority_queues[priority]
                    try:
                        task_info = queue.get_nowait()
                        logger.info("Got task from %s queue", priority.value)
                        break
                    except asyncio.QueueEmpty:
                        continue
                if task_info:
                    # #3470: distribution itself stays on this single loop,
                    # but the agent-facing send runs on a bounded worker —
                    # the loop only waits for a free slot, never for an
                    # agent's HTTP endpoint. Saturation backpressures into
                    # the bounded priority queues via submit_task.
                    await self._delivery_slots.acquire()
                    worker = asyncio.create_task(self._run_distribution(task_info))
                    self._inflight_workers.add(worker)
                    worker.add_done_callback(self._inflight_workers.discard)
                    continue
                # All queues empty: sleep until submit_task signals. The
                # clear-then-recheck closes the lost-wakeup window.
                self._work_event.clear()
                if all(queue.empty() for queue in self.priority_queues.values()):
                    await self._work_event.wait()
            except _OPS_ERRORS as e:
                logger.error("Error in distribution loop: %s", e)
                await asyncio.sleep(1)

    async def _run_distribution(self, task_info: dict[str, Any]) -> None:
        """Run one distribution on a delivery slot; always release it (#3470)."""
        try:
            await self._distribute_task(task_info)
        # worker isolation: one bad task must not kill the pool
        except Exception:  # noqa: BLE001
            logger.exception(
                "Distribution worker failed for task %s",
                task_info.get("task_data", {}).get("task_id"),
            )
        finally:
            # asyncio.Semaphore.release() is synchronous
            self._delivery_slots.release()  # ratchet: unawaited-async

    async def _distribute_task(self, task_info: dict[str, Any]) -> None:
        """Distribute a single task.

        #3471: a failed send no longer drops the task — the assignment is
        retried against a different agent (up to ``_MAX_SEND_ATTEMPTS``,
        excluding agents that already failed this task) before the task is
        counted failed. Each failed attempt still fails its assignment so
        capacity accounting stays truthful (#1749).
        """
        start_time = datetime.now(UTC)
        try:
            # #3473: a caller-chosen task_id that already has a pending
            # assignment is owned by the distribution pipeline — sending
            # again would deliver the task twice. Terminal records fall
            # through: a failed/expired assignment may be resubmitted.
            caller_task_id = task_info["task_data"].get("task_id")
            if caller_task_id is not None:
                existing = self.load_balancer.get_assignment(str(caller_task_id))
                if existing is not None and existing.status == "pending":
                    logger.info(
                        "Task %s already has a pending assignment to %s — skipping duplicate send (#3473)",
                        caller_task_id,
                        existing.agent_id,
                    )
                    return
            excluded_agents: set[str] = set()
            send_success = False
            for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
                agent_id = await self.load_balancer.assign_task(
                    task_info["task_data"],
                    task_info["requirements"],
                    chain_id=task_info.get("chain_id"),
                    exclude_agents=excluded_agents,
                    submitter=task_info.get("submitter"),
                    payout_agent=task_info.get("payout_agent"),
                )
                if not agent_id:
                    break
                # assign_task writes the correlated task_id back into
                # task_data; fall back to a fresh id for safety.
                assignment_task_id = str(task_info["task_data"].get("task_id") or uuid.uuid4())
                # #3027: the assignment record now exists — tombstone the
                # task's escrow rows immediately so a later terminal-map
                # eviction cannot make a distributed escrow read as an
                # undistributed orphan to the sweeper.
                self._mark_escrows_distributed(assignment_task_id)
                task_message = create_task_message(
                    sender_id="task_distributor",
                    receiver_id=agent_id,
                    task_type=task_info["task_data"].get("task_type", "unknown"),
                    task_data=task_info["task_data"],
                    task_id=assignment_task_id,
                )
                send_success = await self._send_task_to_agent(agent_id, task_message)
                if send_success:
                    self.load_balancer.record_send_success(agent_id)
                    self.distribution_stats["tasks_distributed"] += 1
                    break
                # #1749: a failed send used to leave pending_tasks
                # elevated forever — fail the assignment so capacity
                # accounting stays truthful.
                logger.warning("Failed to send task to agent %s (attempt %d/%d)", agent_id, attempt, _MAX_SEND_ATTEMPTS)
                self.load_balancer.record_send_failure(agent_id)
                self.load_balancer.fail_task(assignment_task_id, error_message="send_failed")
                excluded_agents.add(agent_id)
            if not send_success:
                if excluded_agents:
                    logger.warning(
                        "Task delivery failed on all %d attempt(s); agents tried: %s",
                        _MAX_SEND_ATTEMPTS,
                        sorted(excluded_agents),
                    )
                else:
                    logger.warning("Failed to distribute task: no suitable agent found")
                await self._retry_or_fail_distribution(task_info)
        except _OPS_ERRORS as e:
            logger.error("Error distributing task: %s", e)
            await self._retry_or_fail_distribution(task_info)
        finally:
            distribution_time = (datetime.now(UTC) - start_time).total_seconds()
            total_distributed = self.distribution_stats["tasks_distributed"]
            self.distribution_stats["avg_distribution_time"] = (
                (self.distribution_stats["avg_distribution_time"] * (total_distributed - 1) + distribution_time)
                / total_distributed
                if total_distributed > 0
                else distribution_time
            )

    async def _retry_or_fail_distribution(self, task_info: dict[str, Any]) -> None:
        """Terminal-failure entry point for a delivery pass: requeue inside the
        grace window, otherwise count the failure and fire the callback.
        Call sites stay branch-free — the distribution function's complexity
        is ratcheted (c901)."""
        if self._requeue_within_grace(task_info):
            return
        self.distribution_stats["tasks_failed"] += 1
        await self._notify_distribution_failed(task_info)

    def _task_age_seconds(self, task_info: dict[str, Any]) -> float:
        """Age of the queued task from its first submission."""
        submitted = task_info.get("submitted_at")
        if isinstance(submitted, datetime):
            return (datetime.now(UTC) - submitted).total_seconds()
        return 0.0

    def _requeue_within_grace(self, task_info: dict[str, Any]) -> bool:
        """#4494: a delivery failure inside the grace window requeues instead of
        firing the terminal refund callback.

        The verdict must grant at least one full quote round-trip — and the
        agent re-registration cadence — before declaring a task undeliverable:
        a same-second verdict refunds a hire whose provider was about to
        quote, exactly the race that broke paid hiring on the fixed mesh.
        Returns True when the task was requeued (the caller must NOT count it
        failed or fire the callback). Past the window — or when the queue
        cannot take the re-entry — returns False and the terminal path runs.
        """
        grace = _settings.task_distribution_grace_seconds
        # A missing timestamp starts the clock now rather than disabling the
        # window either way — aged-at-zero forever would requeue endlessly,
        # aged-at-infinity would instant-refund, and both are wrong.
        if not isinstance(task_info.get("submitted_at"), datetime):
            task_info["submitted_at"] = datetime.now(UTC)
        if grace <= 0 or self._task_age_seconds(task_info) >= grace:
            return False
        delay = max(0.0, _settings.task_distribution_retry_seconds)
        task_info["requeue_count"] = int(task_info.get("requeue_count") or 0) + 1
        logger.info(
            "Requeuing task %s for delivery retry %d in %.0fs (age %.1fs < grace %.0fs) (#4494)",
            task_info["task_data"].get("task_id"),
            task_info["requeue_count"],
            delay,
            self._task_age_seconds(task_info),
            grace,
        )
        create_task_with_logging(self._delayed_requeue(task_info, delay), name="task_distribution_requeue")
        return True

    async def _delayed_requeue(self, task_info: dict[str, Any], delay: float) -> None:
        """Re-enter the task onto its priority queue after the retry delay.

        A full queue degrades to the terminal failure path — the buyer is
        refunded rather than the task silently vanishing."""
        if delay > 0:
            await asyncio.sleep(delay)
        priority = task_info.get("priority", TaskPriority.NORMAL)
        try:
            self.priority_queues[priority].put_nowait(task_info)
        except asyncio.QueueFull:
            logger.warning(
                "Requeue failed for task %s: %s queue full — falling through to terminal failure",
                task_info["task_data"].get("task_id"),
                priority.value,
            )
            self.distribution_stats["tasks_failed"] += 1
            await self._notify_distribution_failed(task_info)
            return
        self._work_event.set()  # ratchet: unawaited-async

    async def _notify_distribution_failed(self, task_info: dict[str, Any]) -> None:
        """Await the submitter's failure callback once (#3384).

        The callback owns the refund policy (the router's
        ``_refund_escrow_after_failed_distribution``); the distributor only
        guarantees it runs on every terminal delivery failure — no eligible
        agent, all send attempts failed, or a distribution exception. A
        callback error must never kill the worker loop.
        """
        callback = task_info.get("on_distribution_failed")
        if callback is None:
            return
        try:
            await callback()
        # containment: the worker survives a bad callback
        except Exception:  # noqa: BLE001
            logger.exception(
                "distribution-failed callback raised for task %s",
                task_info.get("task_data", {}).get("task_id"),
            )

    def _mark_escrows_distributed(self, task_id: str) -> None:
        """Best-effort distributed tombstone on the task's escrow rows (#3027).

        A bookkeeping failure must never break distribution — the sweeper
        still re-stamps on first balancer observation as a fallback.
        """
        mgr = self.payment_escrow
        if mgr is None:
            return
        try:
            mgr.mark_distributed(task_id)
        # tombstone is best-effort bookkeeping
        except Exception:  # noqa: BLE001
            logger.debug("Could not tombstone distributed escrows for task %s", task_id)

    async def _send_task_to_agent(self, agent_id: str, task_message: AgentMessage) -> bool:
        """Send task to agent via HTTP"""
        try:
            agent_info = self.load_balancer.registry.get_agent_by_id(agent_id)
            if not agent_info:
                logger.error("Agent %s not found in registry", agent_id)
                return False
            http_endpoint = agent_info.endpoints.get("http")
            if not http_endpoint:
                logger.error("Agent %s has no HTTP endpoint", agent_id)
                return False
            # SSRF-AUDIT-1 (#1523): send-time revalidation — registry records
            # loaded from Redis predate the registration gate and could carry
            # a loopback/link-local/metadata target.
            try:
                await avalidate_fleet_outbound_url(http_endpoint)
            except ValueError as e:
                logger.warning("Refusing task delivery to agent %s: unsafe endpoint (%s)", agent_id, e)
                return False
            message_dict = task_message.to_dict()

            def convert_datetime(obj: Any) -> str | dict[str, Any] | list[Any] | Any:
                if isinstance(obj, datetime):
                    return obj.isoformat()
                elif isinstance(obj, dict):
                    return {k: convert_datetime(v) for k, v in obj.items()}
                elif isinstance(obj, list):
                    return [convert_datetime(item) for item in obj]
                return obj

            message_dict["payload"] = convert_datetime(message_dict["payload"])
            return await self._post_task_delivery(http_endpoint, message_dict, agent_id)
        except _OPS_ERRORS as e:
            logger.error("Error sending task to agent %s: %s", agent_id, e)
            return False

    async def _post_task_delivery(self, http_endpoint: str, message_dict: dict[str, Any], agent_id: str) -> bool:
        """POST the task message with a hard total deadline and a streamed,
        size-capped response read (#3470).

        httpx timeouts are per-phase — a slow-drip response resets the read
        timeout on every chunk, so ``asyncio.timeout`` is the real deadline.
        The body is consumed in chunks and aborted past
        ``_delivery_max_response_bytes`` instead of being buffered whole.
        """
        import httpx

        try:
            async with asyncio.timeout(self._delivery_timeout):
                async with httpx.AsyncClient(timeout=self._delivery_timeout) as client:
                    async with client.stream("POST", f"{http_endpoint}/tasks/execute", json=message_dict) as response:
                        if response.status_code not in (200, 201, 202):
                            logger.error("Failed to send task to agent %s: %s", agent_id, response.status_code)
                            return False
                        received = 0
                        async for chunk in response.aiter_bytes(_DELIVERY_READ_CHUNK):
                            received += len(chunk)
                            if received > self._delivery_max_response_bytes:
                                logger.error(
                                    "Task delivery response from agent %s exceeded %d bytes — aborting (#3470)",
                                    agent_id,
                                    self._delivery_max_response_bytes,
                                )
                                return False
            logger.info("Task sent successfully to agent %s", agent_id)
            return True
        except TimeoutError:
            logger.error(
                "Task delivery to agent %s exceeded %.1fs total deadline (#3470)",
                agent_id,
                self._delivery_timeout,
            )
            return False

    # #1749: ``_simulate_task_completion`` removed — it was dead code and the
    # only ``complete_task`` caller, which is why pending_tasks never
    # decremented in production. Real completion now flows through
    # ``/tasks/{task_id}/complete|fail`` and ``expire_stale_assignments``.

    def get_distribution_stats(self) -> dict[str, Any]:
        """Get distribution statistics"""
        return {
            **self.distribution_stats,
            "load_balancer_stats": self.load_balancer.get_load_balancing_stats(),
            "queue_sizes": {priority.value: queue.qsize() for priority, queue in self.priority_queues.items()},
        }

    def get_queue_sizes(self) -> dict[str, int]:
        """Get sizes of all priority queues"""
        return {priority.value: queue.qsize() for priority, queue in self.priority_queues.items()}

    def clear_queue(self, priority: TaskPriority) -> list[dict[str, Any]]:
        """Clear all tasks from a priority queue, returning the drained items.

        #3395: the caller needs the items — a queued task can carry a locked
        # escrow whose ``on_distribution_failed`` refund must still run, or
        clearing the queue strands buyer funds until the timeout sweep.
        """
        queue = self.priority_queues[priority]
        cleared: list[dict[str, Any]] = []
        while not queue.empty():
            try:
                cleared.append(queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        logger.info("Cleared %s tasks from %s queue", len(cleared), priority.value)
        return cleared


async def refund_cleared_tasks(cleared: list[dict[str, Any]], *, priority: str) -> int:
    """Run each drained task's ``on_distribution_failed`` refund (#3395).

    A cleared task can carry a locked escrow; dropping it without running
    the refund strands buyer funds until the timeout sweep. One bad refund
    must not strand the rest.
    """
    for item in cleared:
        callback = item.get("on_distribution_failed") if isinstance(item, dict) else None
        if callback is None:
            continue
        try:
            await callback()
        # one bad refund must not strand the rest
        except Exception:  # noqa: BLE001
            logger.exception("Queue-clear refund callback failed for %s task", priority)
    return len(cleared)
