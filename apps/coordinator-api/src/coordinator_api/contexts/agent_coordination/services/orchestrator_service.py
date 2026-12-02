"""
AI Agent Service for Verifiable AI Agent Orchestration
Implements core orchestration logic and state management for AI agent workflows
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select, update

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

from coordinator_api.storage.db import detached_session_factory
from coordinator_api.utils.client_resolver import resolve_client

from coordinator_api.contexts.agent_coordination.domain.agent import (
    AgentExecution,
    AgentExecutionRequest,
    AgentExecutionResponse,
    AgentExecutionStatus,
    AgentStatus,
    AgentStep,
    AgentStepExecution,
    AIAgentWorkflow,
    StepType,
    VerificationLevel,
)
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)

# Non-terminal execution states — terminal rows are immutable (#1806 / #1424).
_EXECUTION_ACTIVE_STATUSES = (AgentStatus.PENDING, AgentStatus.RUNNING)

# Expected failure surface for the best-effort handlers below: sqlmodel
# session/DBAPI errors plus data-shape and runtime errors from in-memory
# verification and step bookkeeping. RuntimeError preserves catch of
# abort-style raises; BaseExceptions still propagate.
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    SQLAlchemyError,
)


class CoordinatorClient:
    """Mock coordinator client for agent orchestration"""

    pass


class AgentStateManager:
    """Manages persistent state for AI agent executions"""

    def __init__(self, session: Session) -> None:
        self.session = session
        # Session is sync SQLModel used via run_in_threadpool; concurrent
        # coroutines would otherwise touch it from different worker threads
        # at once (sqlite3.InterfaceError / unsafe cross-thread session use).
        self._lock = asyncio.Lock()

    async def create_execution(
        self, workflow_id: str, client_id: str, verification_level: VerificationLevel = VerificationLevel.BASIC
    ) -> AgentExecution:
        """Create a new agent execution record"""
        async with self._lock:
            resolved_client_id, client_ref = await run_in_threadpool(resolve_client, self.session, client_id, auto_create=True)
            execution = AgentExecution(
                workflow_id=workflow_id,
                client_id=resolved_client_id,
                client_ref=client_ref,
                verification_level=verification_level,
            )
            self.session.add(execution)
            (await run_in_threadpool(self.session.commit))
            (await run_in_threadpool(self.session.refresh, execution))
            logger.info("Created agent execution: %s", execution.id)
            return execution

    async def update_execution_status(self, execution_id: str, status: AgentStatus, **kwargs: Any) -> AgentExecution:
        """Update execution status and related fields"""
        async with self._lock:
            stmt = (
                update(AgentExecution)
                .where(
                    col(AgentExecution.id) == execution_id,
                    col(AgentExecution.status).in_(_EXECUTION_ACTIVE_STATUSES),
                )
                .values(status=status, updated_at=datetime.now(UTC), **kwargs)
                .execution_options(synchronize_session=False)
            )
            result = await run_in_threadpool(self.session.execute, stmt)
            await run_in_threadpool(self.session.commit)
            execution = await run_in_threadpool(self.session.get, AgentExecution, execution_id)
            if execution is None:
                raise ValueError(f"Execution {execution_id} not found after update")
            if getattr(result, "rowcount", 0) != 1:
                logger.info(
                    "Skipped stale execution status update for %s (current=%s, attempted=%s)",
                    execution_id,
                    execution.status,
                    status,
                )
                return execution
            logger.info("Updated execution %s status to %s", execution_id, status)
            return execution

    async def get_execution(self, execution_id: str) -> AgentExecution | None:
        """Get execution by ID"""
        async with self._lock:
            return await run_in_threadpool(self.session.get, AgentExecution, execution_id)

    async def get_workflow(self, workflow_id: str) -> AIAgentWorkflow | None:
        """Get workflow by ID"""
        async with self._lock:
            return await run_in_threadpool(self.session.get, AIAgentWorkflow, workflow_id)

    async def get_workflow_steps(self, workflow_id: str) -> list[AgentStep]:
        """Get all steps for a workflow"""
        async with self._lock:
            stmt = (
                select(AgentStep).where(AgentStep.workflow_id == workflow_id).order_by(AgentStep.step_order)  # type: ignore[arg-type]
            )
            return (await run_in_threadpool(self.session.execute, stmt)).scalars().all()  # type: ignore[return-value]

    async def create_step_execution(self, execution_id: str, step_id: str) -> AgentStepExecution:
        """Create a step execution record"""
        async with self._lock:
            step_execution = AgentStepExecution(execution_id=execution_id, step_id=step_id)
            self.session.add(step_execution)
            (await run_in_threadpool(self.session.commit))
            (await run_in_threadpool(self.session.refresh, step_execution))
            return step_execution

    async def update_step_execution(self, step_execution_id: str, **kwargs: Any) -> AgentStepExecution:
        """Update step execution"""
        async with self._lock:
            stmt = (
                update(AgentStepExecution)
                .where(AgentStepExecution.id == step_execution_id)  # type: ignore[arg-type]
                .values(updated_at=datetime.now(UTC), **kwargs)
            )
            (await run_in_threadpool(self.session.execute, stmt))
            await run_in_threadpool(self.session.commit)
            step_execution = await run_in_threadpool(self.session.get, AgentStepExecution, step_execution_id)
            if step_execution is None:
                raise ValueError(f"Step execution {step_execution_id} not found after update")
            return step_execution


class AgentVerifier:
    """Handles verification of agent executions"""

    def __init__(self, cuda_accelerator: Any = None) -> None:
        self.cuda_accelerator = cuda_accelerator

    async def verify_step_execution(
        self, step_execution: AgentStepExecution, verification_level: VerificationLevel
    ) -> dict[str, Any]:
        """Verify a single step execution"""
        verification_result: dict[str, Any] = {
            "verified": False,
            "proof": None,
            "verification_time": 0.0,
            "verification_level": verification_level,
        }
        try:
            if verification_level == VerificationLevel.ZERO_KNOWLEDGE:
                verification_result = await self._zk_verify_step(step_execution)
            elif verification_level == VerificationLevel.FULL:
                verification_result = await self._full_verify_step(step_execution)
            else:
                verification_result = await self._basic_verify_step(step_execution)
        except _OPS_ERRORS as e:
            logger.error("Step verification failed: %s", e)
            verification_result["error"] = str(e)
        return verification_result

    async def _basic_verify_step(self, step_execution: AgentStepExecution) -> dict[str, Any]:
        """Basic verification of step execution"""
        start_time = datetime.now(UTC)
        verified = (
            step_execution.status == AgentStatus.COMPLETED
            and step_execution.output_data is not None
            and (step_execution.error_message is None)
        )
        verification_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "verified": verified,
            "proof": None,
            "verification_time": verification_time,
            "verification_level": VerificationLevel.BASIC,
            "checks": ["completion", "output_presence", "error_free"],
        }

    async def _full_verify_step(self, step_execution: AgentStepExecution) -> dict[str, Any]:
        """Full verification with additional checks"""
        start_time = datetime.now(UTC)
        basic_result = await self._basic_verify_step(step_execution)
        if not basic_result["verified"]:
            return basic_result
        additional_checks = []
        if step_execution.execution_time and step_execution.execution_time < 3600:
            additional_checks.append("reasonable_execution_time")
        else:
            basic_result["verified"] = False
        if step_execution.memory_usage and step_execution.memory_usage < 8192:
            additional_checks.append("reasonable_memory_usage")
        verification_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "verified": basic_result["verified"],
            "proof": None,
            "verification_time": verification_time,
            "verification_level": VerificationLevel.FULL,
            "checks": basic_result["checks"] + additional_checks,
        }

    async def _zk_verify_step(self, step_execution: AgentStepExecution) -> dict[str, Any]:
        """Zero-knowledge proof verification

        Note: Full ZK proof implementation requires integration with ZK-SNARKs/ZK-STARKs libraries.
        Currently using full verification as fallback. Future implementation should:
        1. Generate ZK proof from step execution
        2. Verify proof against public parameters
        3. Return verification result with proof hash
        """
        datetime.now(UTC)
        result = await self._full_verify_step(step_execution)
        result["verification_level"] = VerificationLevel.ZERO_KNOWLEDGE
        result["note"] = "ZK verification using full verification fallback (requires ZK-SNARKs integration)"
        return result


class AIAgentOrchestrator:
    """Orchestrates execution of AI agent workflows"""

    def __init__(
        self,
        session: Session,
        coordinator_client: CoordinatorClient,
        session_factory: Callable[[], Session] | None = None,
    ) -> None:
        self.session = session
        self.coordinator = coordinator_client
        self._session_factory = session_factory or detached_session_factory(session)
        self.state_manager = AgentStateManager(session)
        self.verifier = AgentVerifier()

    async def execute_workflow(self, request: AgentExecutionRequest, client_id: str) -> AgentExecutionResponse:
        """Execute an AI agent workflow with verification"""
        workflow = await self.state_manager.get_workflow(request.workflow_id)
        if not workflow:
            raise ValueError(f"Workflow not found: {request.workflow_id}")
        execution = await self.state_manager.create_execution(
            workflow_id=request.workflow_id,
            client_id=client_id,
            verification_level=request.verification_level or VerificationLevel.BASIC,
        )
        try:
            await self.state_manager.update_execution_status(
                execution.id, status=AgentStatus.RUNNING, started_at=datetime.now(UTC), total_steps=len(workflow.steps)
            )
            create_task_with_logging(
                self._execute_steps_detached(self._session_factory, self.coordinator, execution.id, dict(request.inputs)),
                name="execute_steps_async",
            )
            return AgentExecutionResponse(  # not-money: strategy/score computation, not a settled amount
                execution_id=execution.id,
                workflow_id=workflow.id,
                status=execution.status,
                current_step=0,
                total_steps=len(workflow.steps),
                started_at=execution.started_at,
                estimated_completion=self._estimate_completion(execution),
                current_cost=0.0,
                estimated_total_cost=self._estimate_cost(workflow),
            )
        except Exception as e:
            await self._handle_execution_failure(execution.id, e)
            raise

    async def get_execution_status(self, execution_id: str) -> AgentExecutionStatus:
        """Get current execution status"""
        execution = await self.state_manager.get_execution(execution_id)
        if not execution:
            raise ValueError(f"Execution not found: {execution_id}")
        return AgentExecutionStatus(
            execution_id=execution.id,
            workflow_id=execution.workflow_id,
            status=execution.status,
            current_step=execution.current_step,
            total_steps=execution.total_steps,
            step_states=execution.step_states,
            final_result=execution.final_result,
            error_message=execution.error_message,
            started_at=execution.started_at,
            completed_at=execution.completed_at,
            total_execution_time=execution.total_execution_time,
            total_cost=execution.total_cost,
            verification_proof=execution.verification_proof,
        )

    @staticmethod
    async def _execute_steps_detached(
        session_factory: Callable[[], Session],
        coordinator_client: CoordinatorClient,
        execution_id: str,
        inputs: dict[str, Any],
    ) -> None:
        """Execute workflow steps in a session owned by the background task."""
        with session_factory() as session:
            orchestrator = AIAgentOrchestrator(session, coordinator_client, session_factory=session_factory)
            await orchestrator._execute_steps_async(execution_id, inputs)

    async def _execute_steps_async(self, execution_id: str, inputs: dict[str, Any]) -> None:
        """Execute workflow steps in dependency order"""
        try:
            execution = await self.state_manager.get_execution(execution_id)
            workflow = await self.state_manager.get_workflow(execution.workflow_id)  # type: ignore[union-attr]
            steps = await self.state_manager.get_workflow_steps(workflow.id)  # type: ignore[union-attr]
            step_order = self._build_execution_order(steps, workflow.dependencies)  # type: ignore[union-attr]
            current_inputs = inputs.copy()
            step_results = {}
            for step_id in step_order:
                step = next(s for s in steps if s.id == step_id)
                step_result = await self._execute_single_step(execution_id, step, current_inputs)
                # step_states/final_result are JSON columns — store a
                # serializable dump, not the ORM instance.
                step_results[step_id] = step_result.model_dump(mode="json")
                if step_result.output_data:
                    current_inputs.update(step_result.output_data)
                await self.state_manager.update_execution_status(
                    execution_id,
                    status=AgentStatus.RUNNING,
                    current_step=execution.current_step + 1,  # type: ignore[union-attr]
                    completed_steps=execution.completed_steps + 1,  # type: ignore[union-attr]
                    step_states=step_results,
                )
            await self._complete_execution(execution_id, step_results)
        except _OPS_ERRORS as e:
            await self._handle_execution_failure(execution_id, e)

    async def _execute_single_step(self, execution_id: str, step: AgentStep, inputs: dict[str, Any]) -> AgentStepExecution:
        """Execute a single step"""
        step_execution = await self.state_manager.create_step_execution(execution_id, step.id)
        try:
            await self.state_manager.update_step_execution(
                step_execution.id, status=AgentStatus.RUNNING, started_at=datetime.now(UTC), input_data=inputs
            )
            if step.step_type == StepType.INFERENCE:
                result = await self._execute_inference_step(step, inputs)
            elif step.step_type == StepType.TRAINING:
                result = await self._execute_training_step(step, inputs)
            elif step.step_type == StepType.DATA_PROCESSING:
                result = await self._execute_data_processing_step(step, inputs)
            else:
                result = await self._execute_custom_step(step, inputs)
            await self.state_manager.update_step_execution(
                step_execution.id,
                status=AgentStatus.COMPLETED,
                completed_at=datetime.now(UTC),
                output_data=result.get("output"),
                execution_time=result.get("execution_time", 0.0),
                gpu_accelerated=result.get("gpu_accelerated", False),
                memory_usage=result.get("memory_usage"),
            )
            if step.requires_proof:
                verification_result = await self.verifier.verify_step_execution(step_execution, step.verification_level)
                await self.state_manager.update_step_execution(
                    step_execution.id,
                    step_proof=verification_result,
                    verification_status="verified" if verification_result["verified"] else "failed",
                )
            return step_execution
        except Exception as e:
            await self.state_manager.update_step_execution(
                step_execution.id, status=AgentStatus.FAILED, completed_at=datetime.now(UTC), error_message=str(e)
            )
            raise

    async def _execute_inference_step(self, step: AgentStep, inputs: dict[str, Any]) -> dict[str, Any]:
        """Execute inference step

        Note: ML inference service integration requires:
        1. Connection to inference service (Ollama, custom API, etc.)
        2. Model selection and loading
        3. Input preprocessing and validation
        4. Output postprocessing
        Currently using simulated inference for testing purposes.
        """
        start_time = datetime.now(UTC)
        await asyncio.sleep(0.1)
        execution_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "output": {"prediction": "simulated_result", "confidence": 0.95},
            "execution_time": execution_time,
            "gpu_accelerated": False,
            "memory_usage": 128.5,
        }

    async def _execute_training_step(self, step: AgentStep, inputs: dict[str, Any]) -> dict[str, Any]:
        """Execute training step

        Note: ML training service integration requires:
        1. Connection to training infrastructure (GPU clusters, distributed training)
        2. Dataset loading and preprocessing
        3. Training loop execution with monitoring
        4. Model checkpointing and validation
        Currently using simulated training for testing purposes.
        """
        start_time = datetime.now(UTC)
        await asyncio.sleep(0.5)
        execution_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "output": {"model_updated": True, "training_loss": 0.123},
            "execution_time": execution_time,
            "gpu_accelerated": True,
            "memory_usage": 512.0,
        }

    async def _execute_data_processing_step(self, step: AgentStep, inputs: dict[str, Any]) -> dict[str, Any]:
        """Execute data processing step"""
        start_time = datetime.now(UTC)
        await asyncio.sleep(0.05)
        execution_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "output": {"processed_records": 1000, "data_validated": True},
            "execution_time": execution_time,
            "gpu_accelerated": False,
            "memory_usage": 64.0,
        }

    async def _execute_custom_step(self, step: AgentStep, inputs: dict[str, Any]) -> dict[str, Any]:
        """Execute custom step"""
        start_time = datetime.now(UTC)
        await asyncio.sleep(0.2)
        execution_time = (datetime.now(UTC) - start_time).total_seconds()
        return {
            "output": {"custom_result": "completed", "metadata": inputs},
            "execution_time": execution_time,
            "gpu_accelerated": False,
            "memory_usage": 256.0,
        }

    def _build_execution_order(self, steps: list[AgentStep], dependencies: dict[str, list[str]]) -> list[str]:
        """Build execution order based on dependencies"""
        step_ids = [step.id for step in steps]
        ordered_steps = []
        remaining_steps = step_ids.copy()
        while remaining_steps:
            ready_steps = []
            for step_id in remaining_steps:
                step_deps = dependencies.get(step_id, [])
                if all(dep in ordered_steps for dep in step_deps):
                    ready_steps.append(step_id)
            if not ready_steps:
                raise ValueError("Circular dependency detected in workflow")
            for step_id in ready_steps:
                ordered_steps.append(step_id)
                remaining_steps.remove(step_id)
        return ordered_steps

    async def _complete_execution(self, execution_id: str, step_results: dict[str, Any]) -> None:
        """Mark execution as completed"""
        completed_at = datetime.now(UTC)
        execution = await self.state_manager.get_execution(execution_id)
        started_at = execution.started_at  # type: ignore[union-attr]
        if started_at is not None and started_at.tzinfo is None:
            # SQLite round-trips datetimes without tzinfo — normalize before subtracting
            started_at = started_at.replace(tzinfo=UTC)
        total_execution_time = (completed_at - started_at).total_seconds() if started_at else 0.0
        await self.state_manager.update_execution_status(
            execution_id,
            status=AgentStatus.COMPLETED,
            completed_at=completed_at,
            total_execution_time=total_execution_time,
            final_result={"step_results": step_results},
        )

    async def _handle_execution_failure(self, execution_id: str, error: Exception) -> None:
        """Handle execution failure"""
        await self.state_manager.update_execution_status(
            execution_id, status=AgentStatus.FAILED, completed_at=datetime.now(UTC), error_message=str(error)
        )

    def _estimate_completion(self, execution: AgentExecution) -> datetime | None:
        """Estimate completion time"""
        if not execution.started_at:
            return None
        estimated_duration = execution.total_steps * 30
        return execution.started_at + timedelta(seconds=estimated_duration)

    def _estimate_cost(self, workflow: AIAgentWorkflow) -> float | None:
        """Estimate total execution cost"""
        base_cost = 0.01  # not-money: strategy/score computation, not a settled amount
        per_step_cost = 0.01  # not-money: strategy/score computation, not a settled amount
        return base_cost + len(workflow.steps) * per_step_cost
