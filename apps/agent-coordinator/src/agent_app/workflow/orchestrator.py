"""
Workflow Orchestration Engine for AITBC Agent Coordinator
Implements multi-agent workflow execution with Redis persistence
"""

import asyncio
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
_OPS_ERRORS: tuple[type[Exception], ...] = _OPS_ERRORS

#: Caller-supplied step limits (#3478). ``max_retries=-1`` used to make
#: ``range(max_retries + 1)`` empty — the step never ran, was still
#: removed from ``remaining``, and the execution ended COMPLETED. Huge
#: values spun a synchronous retry loop that blocked the event loop.
MAX_STEP_TIMEOUT = 86400.0
MAX_STEP_RETRIES = 100
#: Bounded exponential backoff between step retry attempts so retries
#: yield the event loop instead of spinning synchronously.
_RETRY_BACKOFF_BASE = 0.25
_RETRY_BACKOFF_CAP = 5.0

_ops_error_types_cache: tuple[type[Exception], ...] | None = None


def _ops_error_types() -> tuple[type[Exception], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the orchestrator lazy-imports the optional client) —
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


class WorkflowStatus(StrEnum):
    """Workflow execution status"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class StepStatus(StrEnum):
    """Workflow step status"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class WorkflowStep:
    """Single step in a workflow"""

    step_id: str
    agent_id: str
    action: str
    parameters: dict[str, Any] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    timeout: float = 300
    retry_count: int = 0
    max_retries: int = 3
    status: StepStatus = StepStatus.PENDING
    result: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        status_value = self.status.value if hasattr(self.status, "value") else str(self.status)
        return {
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "action": self.action,
            "parameters": self.parameters,
            "dependencies": self.dependencies,
            "timeout": self.timeout,
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "status": status_value,
            "result": self.result,
            "error": self.error,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowStep":
        """Create from dictionary"""
        status_str = data.get("status", "pending")
        status = StepStatus(status_str) if isinstance(status_str, str) else status_str
        return cls(
            step_id=data["step_id"],
            agent_id=data["agent_id"],
            action=data["action"],
            parameters=data.get("parameters", {}),
            dependencies=data.get("dependencies", []),
            timeout=data.get("timeout", 300),
            retry_count=data.get("retry_count", 0),
            max_retries=data.get("max_retries", 3),
            status=status,
            result=data.get("result", {}),
            error=data.get("error"),
            started_at=datetime.fromisoformat(data["started_at"]) if data.get("started_at") else None,
            completed_at=datetime.fromisoformat(data["completed_at"]) if data.get("completed_at") else None,
        )


@dataclass
class WorkflowDefinition:
    """Workflow definition"""

    workflow_id: str
    name: str
    description: str = ""
    steps: list[WorkflowStep] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    created_by: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        return {
            "workflow_id": self.workflow_id,
            "name": self.name,
            "description": self.description,
            "steps": [step.to_dict() for step in self.steps],
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowDefinition":
        """Create from dictionary"""
        return cls(
            workflow_id=data["workflow_id"],
            name=data["name"],
            description=data.get("description", ""),
            steps=[WorkflowStep.from_dict(s) for s in data.get("steps", [])],
            created_at=datetime.fromisoformat(data["created_at"]),
            created_by=data.get("created_by", ""),
            metadata=data.get("metadata", {}),
        )


@dataclass
class WorkflowExecution:
    """Workflow execution instance"""

    execution_id: str
    workflow_id: str
    status: WorkflowStatus = WorkflowStatus.PENDING
    current_step_index: int = 0
    results: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    steps: list[WorkflowStep] = field(default_factory=list)
    input_parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        status_value = self.status.value if hasattr(self.status, "value") else str(self.status)
        return {
            "execution_id": self.execution_id,
            "workflow_id": self.workflow_id,
            "status": status_value,
            "current_step_index": self.current_step_index,
            "results": self.results,
            "error": self.error,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "steps": [step.to_dict() for step in self.steps],
            "input_parameters": self.input_parameters,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowExecution":
        """Create from dictionary"""
        status_str = data.get("status", "pending")
        status = WorkflowStatus(status_str) if isinstance(status_str, str) else status_str
        return cls(
            execution_id=data["execution_id"],
            workflow_id=data["workflow_id"],
            status=status,
            current_step_index=data.get("current_step_index", 0),
            results=data.get("results", {}),
            error=data.get("error"),
            started_at=datetime.fromisoformat(data["started_at"]),
            completed_at=datetime.fromisoformat(data["completed_at"]) if data.get("completed_at") else None,
            steps=[WorkflowStep.from_dict(s) for s in data.get("steps", [])],
            input_parameters=data.get("input_parameters", {}),
        )


def _validated_step_timeout(value: Any, index: int) -> float:
    """Step ``timeout`` must be a finite number in ``(0, MAX_STEP_TIMEOUT]`` (#3478)."""
    try:
        timeout = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"step {index} timeout must be a number, got {value!r}") from e
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_STEP_TIMEOUT:
        raise ValueError(f"step {index} timeout must be in (0, {MAX_STEP_TIMEOUT:g}], got {value!r}")
    return timeout


def _validated_step_max_retries(value: Any, index: int) -> int:
    """Step ``max_retries`` must be an int in ``[0, MAX_STEP_RETRIES]`` (#3478).

    ``range(max_retries + 1)`` with a negative value is empty — the step
    never ran yet the execution still ended COMPLETED.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"step {index} max_retries must be an integer, got {value!r}")
    if not 0 <= value <= MAX_STEP_RETRIES:
        raise ValueError(f"step {index} max_retries must be in [0, {MAX_STEP_RETRIES}], got {value!r}")
    return value


class WorkflowOrchestrator:
    """Workflow orchestration engine with Redis persistence"""

    def __init__(self, redis_url: str = "redis://localhost:6379/1") -> None:
        self.redis_url = redis_url
        self.redis_client: Any = None
        self.active_executions: dict[str, WorkflowExecution] = {}
        # #3481: real fallback store for memory-only mode. key ->
        # (serialized value, expiry epoch or None). Same key scheme and
        # TTL semantics as the Redis path so create/execute/status behave
        # identically while Redis is down.
        self._memory_store: dict[str, tuple[str, float | None]] = {}
        # #3479: runner tasks by execution_id so cancel can actually stop
        # the coroutine instead of only relabelling the row.
        self._execution_tasks: dict[str, asyncio.Task[None]] = {}

    def _memory_get(self, key: str) -> str | None:
        """Memory-store read with TTL enforcement."""
        entry = self._memory_store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            del self._memory_store[key]
            return None
        return value

    def _memory_set(self, key: str, value: str, ttl: int | None = None) -> None:
        """Memory-store write; ``ttl`` is seconds until expiry (None = none)."""
        self._memory_store[key] = (value, time.time() + ttl if ttl else None)

    async def start(self) -> None:
        """Start the orchestrator"""
        if not redis_client:
            logger.warning("Redis not available, workflow orchestrator running in memory-only mode")
            return
        self.redis_client = redis_client.from_url(self.redis_url)
        try:
            await self.redis_client.ping()
        except _ops_error_types() as e:
            # #2014: an unreachable Redis must degrade explicitly — every
            # persistence call would otherwise 500 per request. Memory-only
            # mode at least keeps the API shape honest about the warning.
            logger.warning(
                "Redis unreachable at %s (%s) — workflow orchestrator running without persistence",
                self.redis_url,
                e,
            )
            await self.redis_client.aclose()
            self.redis_client = None
            return
        await self._load_active_executions()
        logger.info("Workflow orchestrator started")

    async def stop(self) -> None:
        """Stop the orchestrator"""
        if self.redis_client:
            await self.redis_client.aclose()
        logger.info("Workflow orchestrator stopped")

    async def create_workflow(
        self, name: str, steps: list[dict[str, Any]], created_by: str = "", description: str = ""
    ) -> WorkflowDefinition:
        """Create a new workflow definition"""
        workflow_id = f"wf_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
        workflow_steps = []
        for i, step_data in enumerate(steps):
            step = WorkflowStep(
                step_id=f"{workflow_id}_step_{i}",
                agent_id=step_data.get("agent_id", ""),
                action=step_data.get("action", ""),
                parameters=step_data.get("parameters", {}),
                timeout=_validated_step_timeout(step_data.get("timeout", 300), i),
                max_retries=_validated_step_max_retries(step_data.get("max_retries", 3), i),
            )
            workflow_steps.append(step)
        # #3480: step_ids are minted above, after the request — callers
        # cannot name them. Resolve their name/index dependency refs to
        # the minted ids and reject unsatisfiable graphs at create time.
        self._resolve_step_dependencies(workflow_steps, steps)
        workflow = WorkflowDefinition(
            workflow_id=workflow_id, name=name, description=description, steps=workflow_steps, created_by=created_by
        )
        await self._save_workflow_definition(workflow)
        logger.info("Created workflow %s: %s", workflow_id, name)
        return workflow

    def _resolve_step_dependencies(self, steps: list[WorkflowStep], raw_steps: list[dict[str, Any]]) -> None:
        """Resolve caller-facing dependency refs to minted ``step_id``s (#3480).

        Callers reference steps by ``name``/``step_name`` or by index —
        never by the server-minted id. Duplicate names, numeric names
        (which would collide with index refs), unknown refs, self-deps
        and cycles are rejected here, at create time, instead of failing
        the run later.
        """
        name_to_id: dict[str, str] = {}
        for step, raw in zip(steps, raw_steps, strict=True):
            name = raw.get("name") or raw.get("step_name")
            if name in (None, ""):
                continue
            name = str(name).strip()
            if not name:
                continue
            if name.isdigit():
                raise ValueError(f"workflow step name {name!r} must not be numeric — it collides with index refs")
            if name in name_to_id:
                raise ValueError(f"duplicate workflow step name {name!r}")
            name_to_id[name] = step.step_id
        for step, raw in zip(steps, raw_steps, strict=True):
            refs = raw.get("depends_on", raw.get("dependencies", [])) or []
            if isinstance(refs, str):
                refs = [refs]
            if not isinstance(refs, list):
                raise ValueError(f"step {step.step_id} dependencies must be a list")
            step.dependencies = [self._resolve_dependency_ref(ref, steps, name_to_id) for ref in refs]
            if step.step_id in step.dependencies:
                raise ValueError(f"step {step.step_id} depends on itself")
        self._validate_dependency_graph(steps)

    @staticmethod
    def _resolve_dependency_ref(ref: Any, steps: list[WorkflowStep], name_to_id: dict[str, str]) -> str:
        """One caller ref -> minted step_id: name match, then index."""
        if isinstance(ref, bool):
            raise ValueError(f"invalid dependency reference {ref!r}")
        if isinstance(ref, int):
            if 0 <= ref < len(steps):
                return steps[ref].step_id
            raise ValueError(f"dependency index {ref} out of range (0..{len(steps) - 1})")
        if isinstance(ref, str):
            name = ref.strip()
            if name in name_to_id:
                return name_to_id[name]
            if name.isdigit() and int(name) < len(steps):
                return steps[int(name)].step_id
            raise ValueError(f"unknown dependency {ref!r} — use a step name or index")
        raise ValueError(f"invalid dependency reference {ref!r}")

    @staticmethod
    def _validate_dependency_graph(steps: list[WorkflowStep]) -> None:
        """Kahn topo check — reject cyclic graphs at create time (#3480)."""
        by_id = {s.step_id: s for s in steps}
        dependents: dict[str, list[str]] = {s.step_id: [] for s in steps}
        indegree = {s.step_id: 0 for s in steps}
        for step in steps:
            for dep in step.dependencies:
                if dep not in by_id:
                    raise ValueError(f"step {step.step_id} depends on unknown step {dep}")
                dependents[dep].append(step.step_id)
                indegree[step.step_id] += 1
        ready = [sid for sid, degree in indegree.items() if degree == 0]
        seen = 0
        while ready:
            sid = ready.pop()
            seen += 1
            for dependent in dependents[sid]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    ready.append(dependent)
        if seen != len(steps):
            raise ValueError("cyclic workflow dependencies")

    async def execute_workflow(self, workflow_id: str, input_parameters: dict[str, Any] | None = None) -> WorkflowExecution:
        """Execute a workflow"""
        workflow = await self._load_workflow_definition(workflow_id)
        if not workflow:
            raise ValueError(f"Workflow {workflow_id} not found")
        execution_id = f"exec_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
        execution = WorkflowExecution(
            execution_id=execution_id,
            workflow_id=workflow_id,
            input_parameters=input_parameters or {},
            steps=[WorkflowStep(**s.to_dict()) for s in workflow.steps],
        )
        await self._save_workflow_execution(execution)
        self.active_executions[execution_id] = execution
        task = create_task_with_logging(self._execute_workflow_async(execution), name="execute_workflow_async")
        self._execution_tasks[execution_id] = task
        logger.info("Started workflow execution %s for workflow %s", execution_id, workflow_id)
        return execution

    async def get_execution_status(self, execution_id: str) -> WorkflowExecution | None:
        """Get workflow execution status"""
        if execution_id in self.active_executions:
            return self.active_executions[execution_id]
        return await self._load_workflow_execution(execution_id)

    async def cancel_execution(self, execution_id: str) -> bool:
        """Cancel a workflow execution.

        Returns ``False`` when the execution does not exist; raises
        ``ValueError`` when it already reached a terminal state —
        rewriting COMPLETED/FAILED history to CANCELLED with a 200 was
        the audit defect (#3479).
        """
        execution = await self.get_execution_status(execution_id)
        if not execution:
            return False
        if execution.status in (WorkflowStatus.COMPLETED, WorkflowStatus.FAILED, WorkflowStatus.CANCELLED):
            raise ValueError(f"execution {execution_id} already {execution.status.value}")
        execution.status = WorkflowStatus.CANCELLED
        execution.completed_at = datetime.now(UTC)
        # Stop the runner first: the shared execution object means the
        # runner sees CANCELLED at its next checkpoint, and task.cancel()
        # kills it at the next await point so no terminal write can
        # overwrite the cancellation.
        task = self._execution_tasks.pop(execution_id, None)
        if task is not None and not task.done():
            task.cancel()
        await self._save_workflow_execution(execution)
        if execution_id in self.active_executions:
            del self.active_executions[execution_id]
        logger.info("Cancelled workflow execution %s", execution_id)
        return True

    async def list_workflows(self) -> list[WorkflowDefinition]:
        """List all workflow definitions"""
        if self.redis_client:
            try:
                keys = [key async for key in self.redis_client.scan_iter("workflow:*")]
                workflows = []
                for key in keys:
                    data = await self.redis_client.get(key)
                    if data:
                        workflows.append(WorkflowDefinition.from_dict(json.loads(data)))
                return workflows
            except _ops_error_types() as e:
                logger.error("Error listing workflows: %s", e)
                return []
        # #3481: memory-only mode lists from the fallback store.
        workflows = []
        for key in list(self._memory_store):
            if not key.startswith("workflow:"):
                continue
            data = self._memory_get(key)
            if data:
                workflows.append(WorkflowDefinition.from_dict(json.loads(data)))
        return workflows

    async def list_executions(self, workflow_id: str | None = None) -> list[WorkflowExecution]:
        """List workflow executions"""
        if self.redis_client:
            try:
                pattern = f"execution:{workflow_id}:*" if workflow_id else "execution:*"
                keys = [key async for key in self.redis_client.scan_iter(pattern)]
                executions = []
                for key in keys:
                    data = await self.redis_client.get(key)
                    if data:
                        executions.append(WorkflowExecution.from_dict(json.loads(data)))
                return executions
            except _ops_error_types() as e:
                logger.error("Error listing executions: %s", e)
                return []
        # #3481: memory-only mode lists from the fallback store. Execution
        # keys are "execution:{wf}:{exec}"; "execution_ref:{exec}" index
        # keys do not match the "execution:" prefix.
        prefix = f"execution:{workflow_id}:" if workflow_id else "execution:"
        executions = []
        for key in list(self._memory_store):
            if not key.startswith(prefix):
                continue
            data = self._memory_get(key)
            if data:
                executions.append(WorkflowExecution.from_dict(json.loads(data)))
        return executions

    @staticmethod
    def _is_cancelled(execution: WorkflowExecution) -> bool:
        """#3479: cancellation is observed through the shared execution
        object — a method call keeps mypy from narrowing ``status`` across
        the runner's await points (cancel_execution mutates it)."""
        return execution.status == WorkflowStatus.CANCELLED

    async def _execute_workflow_async(self, execution: WorkflowExecution) -> None:
        """Execute workflow steps asynchronously.

        Steps are now executed in dependency order. If a step's dependencies can never be
        satisfied (missing or cyclic), the workflow fails instead of silently completing.
        """
        if self._is_cancelled(execution):
            # #3479: cancelled between execute_workflow() and the runner's
            # first step — don't resurrect it to RUNNING.
            logger.info("Workflow execution %s stopped: cancelled", execution.execution_id)
            return
        execution.status = WorkflowStatus.RUNNING
        await self._save_workflow_execution(execution)
        try:
            completed_steps: set[str] = set()
            remaining = {step.step_id: step for step in execution.steps}

            while remaining:
                # #3479: cancel_execution shares this object — the
                # per-step checkpoint below and the post-loop check cover
                # every await window (an unsatisfiable raise still lands
                # in the cancelled-aware except), so no check is needed
                # here as well.
                ready_steps = [step for step in remaining.values() if all(dep in completed_steps for dep in step.dependencies)]
                if not ready_steps:
                    missing = [f"{step.step_id} depends on {step.dependencies}" for step in remaining.values()]
                    raise ValueError(f"Unsatisfiable workflow dependencies: {missing}")

                for step in ready_steps:
                    if self._is_cancelled(execution):
                        logger.info("Workflow execution %s stopped: cancelled", execution.execution_id)
                        return
                    await self._run_step(step, execution, completed_steps)
                    del remaining[step.step_id]
                    await self._save_workflow_execution(execution)

            if self._is_cancelled(execution):
                logger.info("Workflow execution %s stopped: cancelled", execution.execution_id)
                return
            execution.status = WorkflowStatus.COMPLETED
            execution.completed_at = datetime.now(UTC)
            await self._save_workflow_execution(execution)
            logger.info("Workflow execution %s completed successfully", execution.execution_id)
        except _ops_error_types() as e:
            if self._is_cancelled(execution):
                # Cancelled mid-flight: keep the cancellation, don't
                # rewrite it FAILED (#3479).
                logger.info("Workflow execution %s stopped: cancelled", execution.execution_id)
                return
            logger.error("Workflow execution %s failed: %s", execution.execution_id, e)
            execution.status = WorkflowStatus.FAILED
            execution.error = str(e)
            execution.completed_at = datetime.now(UTC)
            await self._save_workflow_execution(execution)
        finally:
            self._execution_tasks.pop(execution.execution_id, None)
            if execution.execution_id in self.active_executions:
                del self.active_executions[execution.execution_id]

    async def _run_step(self, step: WorkflowStep, execution: WorkflowExecution, completed_steps: set[str]) -> None:
        """Run one workflow step with its retry budget (#3479 extraction).

        Returns on success; re-raises the last error once ``max_retries``
        is exhausted so the caller fails the execution.
        """
        step.status = StepStatus.RUNNING
        step.started_at = datetime.now(UTC)
        await self._save_workflow_execution(execution)
        # #3478: max(0, …) guarantees ≥1 attempt even for
        # legacy persisted defs that predate create-time
        # validation — a step can never be skipped and still
        # count toward COMPLETED.
        for attempt in range(max(step.max_retries, 0) + 1):
            try:
                if step.action == "sleep":
                    # #3480: 'sleep' actually sleeps — bounded by
                    # the step timeout so a bad duration cannot
                    # park the workflow forever.
                    await asyncio.sleep(self._sleep_seconds(step))
                self._execute_step(step, execution.input_parameters)
                step.status = StepStatus.COMPLETED
                step.completed_at = datetime.now(UTC)
                step.error = None
                completed_steps.add(step.step_id)
                execution.results[step.step_id] = step.result
                return
            except _ops_error_types() as e:
                step.error = str(e)
                step.completed_at = datetime.now(UTC)
                step.retry_count += 1
                logger.warning("Step %s failed (attempt %s/%s): %s", step.step_id, attempt + 1, step.max_retries + 1, e)
                if attempt < step.max_retries:
                    step.status = StepStatus.PENDING
                    # #3478: yield the event loop between
                    # attempts — a synchronous retry spin
                    # blocked the whole coordinator.
                    await asyncio.sleep(min(_RETRY_BACKOFF_BASE * (2**attempt), _RETRY_BACKOFF_CAP))
                else:
                    step.status = StepStatus.FAILED
                    raise

    _NOOP_ACTIONS = ("noop", "sleep", "")

    @staticmethod
    def _sleep_seconds(step: WorkflowStep) -> float:
        """Bounded sleep duration for ``sleep`` steps (#3480).

        ``parameters.seconds`` (or ``duration``) in seconds, clamped to
        ``[0, step.timeout]``; non-numeric/negative/NaN durations fail the
        step instead of sleeping forever.
        """
        raw = step.parameters.get("seconds", step.parameters.get("duration", 0))
        try:
            seconds = float(raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"sleep step {step.step_id} has non-numeric duration {raw!r}") from e
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"sleep step {step.step_id} has invalid duration {raw!r}")
        return min(seconds, float(step.timeout))

    def _execute_step(self, step: WorkflowStep, input_parameters: dict[str, Any]) -> None:
        """Execute a single workflow step.

        ponytail: Only explicit no-op actions are allowed. Any real action without an
        implementation now raises instead of fabricating success.
        """
        if step.action not in self._NOOP_ACTIONS:
            raise NotImplementedError(f"Workflow step action {step.action!r} has no real implementation")

        step.result = {
            "status": "success",
            "output": f"No-op action {step.action} on agent {step.agent_id}",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        logger.info("Executed no-op step %s: %s on %s", step.step_id, step.action, step.agent_id)

    async def _save_workflow_definition(self, workflow: WorkflowDefinition) -> None:
        """Save workflow definition — Redis when available, else memory (#3481).

        Definitions carry no TTL: they are small admin-created config and
        silently expiring after 24 h made ``execute`` 404 on a live
        ``workflow_id``.
        """
        payload = json.dumps(workflow.to_dict())
        key = f"workflow:{workflow.workflow_id}"
        if self.redis_client:
            await self.redis_client.set(key, payload)
        else:
            self._memory_set(key, payload)

    async def _load_workflow_definition(self, workflow_id: str) -> WorkflowDefinition | None:
        """Load workflow definition — Redis when available, else memory."""
        key = f"workflow:{workflow_id}"
        data = await self.redis_client.get(key) if self.redis_client else self._memory_get(key)
        if data:
            return WorkflowDefinition.from_dict(json.loads(data))
        return None

    async def _save_workflow_execution(self, execution: WorkflowExecution) -> None:
        """Save workflow execution — Redis when available, else memory (#3481)."""
        key = f"execution:{execution.workflow_id}:{execution.execution_id}"
        ref_key = f"execution_ref:{execution.execution_id}"
        payload = json.dumps(execution.to_dict())
        if self.redis_client:
            await self.redis_client.set(key, payload, ex=86400)
            # Reverse index so _load_workflow_execution is a direct GET instead of
            # an O(all-executions) scan per lookup (#1530). Same TTL as the row.
            await self.redis_client.set(ref_key, execution.workflow_id, ex=86400)
        else:
            self._memory_set(key, payload, ttl=86400)
            self._memory_set(ref_key, execution.workflow_id, ttl=86400)

    async def _load_workflow_execution(self, execution_id: str) -> WorkflowExecution | None:
        """Load workflow execution — Redis when available, else memory."""
        if not self.redis_client:
            return self._load_workflow_execution_memory(execution_id)
        # Direct lookup via the execution→workflow index written by
        # _save_workflow_execution (#1530). Rows saved before the index
        # existed fall back to a SCAN (still cheaper than the old KEYS).
        ref = await self.redis_client.get(f"execution_ref:{execution_id}")
        if ref:
            workflow_id = ref.decode() if isinstance(ref, bytes) else str(ref)
            data = await self.redis_client.get(f"execution:{workflow_id}:{execution_id}")
            if data:
                return WorkflowExecution.from_dict(json.loads(data))
            return None
        async for key in self.redis_client.scan_iter("execution:*"):
            key_str = key.decode() if isinstance(key, bytes) else key
            if key_str.endswith(f":{execution_id}"):
                data = await self.redis_client.get(key)
                if data:
                    return WorkflowExecution.from_dict(json.loads(data))
        return None

    def _load_workflow_execution_memory(self, execution_id: str) -> WorkflowExecution | None:
        """Memory-store equivalent of the Redis ref-index + suffix scan (#3481)."""
        ref = self._memory_get(f"execution_ref:{execution_id}")
        if ref:
            data = self._memory_get(f"execution:{ref}:{execution_id}")
            return WorkflowExecution.from_dict(json.loads(data)) if data else None
        suffix = f":{execution_id}"
        for key in list(self._memory_store):
            if key.startswith("execution:") and key.endswith(suffix):
                data = self._memory_get(key)
                if data:
                    return WorkflowExecution.from_dict(json.loads(data))
        return None

    async def _load_active_executions(self) -> None:
        """Scan persisted executions at startup; fail interrupted ones (#3481).

        RUNNING/PENDING rows belong to a dead process — their in-memory
        step state is gone, so resuming would re-run completed steps.
        Failing them is the honest terminal state instead of leaving them
        RUNNING forever.
        """
        if not self.redis_client:
            return
        try:
            keys = [key async for key in self.redis_client.scan_iter("execution:*")]
            interrupted = 0
            for key in keys:
                data = await self.redis_client.get(key)
                if not data:
                    continue
                execution = WorkflowExecution.from_dict(json.loads(data))
                if execution.status in (WorkflowStatus.RUNNING, WorkflowStatus.PENDING):
                    execution.status = WorkflowStatus.FAILED
                    execution.error = "execution interrupted by service restart"
                    execution.completed_at = datetime.now(UTC)
                    await self._save_workflow_execution(execution)
                    interrupted += 1
            if interrupted:
                logger.warning("Failed %s workflow executions interrupted by service restart", interrupted)
        except _ops_error_types() as e:
            logger.error("Error loading active executions: %s", e)


_orchestrator: WorkflowOrchestrator | None = None


def get_orchestrator(redis_url: str | None = None) -> WorkflowOrchestrator:
    """Get global orchestrator instance"""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = WorkflowOrchestrator(redis_url=redis_url or "redis://localhost:6379/1")
    return _orchestrator
