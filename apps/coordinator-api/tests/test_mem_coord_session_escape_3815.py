"""Pins for #3815: detached background work must not reuse request sessions."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, select

from coordinator_api.contexts.agent_coordination.domain.agent import (
    AgentExecution,
    AgentExecutionRequest,
    AgentStatus,
    AgentStep,
    AIAgentWorkflow,
)
from coordinator_api.contexts.agent_coordination.services import orchestrator_service as orchestrator_module
from coordinator_api.contexts.agent_coordination.services import performance as performance_module
from coordinator_api.contexts.agent_coordination.services.performance import MetaLearningEngine
from coordinator_api.contexts.agent_coordination.domain.agent_performance import LearningStrategy, MetaLearningModel
from coordinator_api.storage import db as db_module


def _capture_tasks(monkeypatch: pytest.MonkeyPatch, module: Any, coros: list[Any] | None = None) -> list[asyncio.Task[Any]]:
    tasks: list[asyncio.Task[Any]] = []

    def capture(coro: Any, *, name: str) -> asyncio.Task[Any]:
        if coros is not None:
            coros.append(coro)
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    monkeypatch.setattr(module, "create_task_with_logging", capture)
    return tasks


def _recording_detached_factory(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[Session]:
    """Wrap the module's detached-session factory and record what it creates."""
    created: list[Session] = []
    real_factory = db_module.detached_session_factory

    def spy(session: Session) -> Any:
        factory = real_factory(session)

        def recording_factory() -> Session:
            produced = factory()
            created.append(produced)
            return produced

        return recording_factory

    monkeypatch.setattr(module, "detached_session_factory", spy)
    return created


async def test_meta_training_task_uses_detached_session(
    db_session: Session, db_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_sessions = _recording_detached_factory(monkeypatch, performance_module)
    tasks = _capture_tasks(monkeypatch, performance_module)
    engine = MetaLearningEngine()

    model = await engine.create_meta_learning_model(
        db_session, "pin-3815", ["cnn"], LearningStrategy.TRANSFER_LEARNING, ["text_generation"]
    )
    model_id = model.model_id
    db_session.close()
    assert tasks
    await asyncio.gather(*tasks)

    assert created_sessions
    assert all(session is not db_session for session in created_sessions)
    with Session(db_engine) as verify_session:
        row = verify_session.exec(select(MetaLearningModel).where(MetaLearningModel.model_id == model_id)).one()
        assert row.status == "ready"


def _method_tree(path: Path, class_name: str, method_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method_name:
                    return item
    raise AssertionError(f"{class_name}.{method_name} not found in {path}")


def _assert_training_task_is_detached(path: Path, class_name: str, train_method: str) -> None:
    create_method = _method_tree(
        path, class_name, "create_fusion_model" if class_name == "MultiModalFusionEngine" else "create_rl_agent"
    )
    passes_request_session = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == train_method
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "session"
        for node in ast.walk(create_method)
    )
    assert not passes_request_session, "background training must not close over the request-scoped session"
    source = ast.get_source_segment(path.read_text(), create_method) or ""
    assert "detached_session_factory" in source, "background training must create its session from a detached factory"


def test_fusion_training_task_does_not_capture_request_session() -> None:
    _assert_training_task_is_detached(
        Path(__file__).parents[1] / "src/coordinator_api/contexts/multimodal/services/multi_modal_fusion/fusion_engine.py",
        "MultiModalFusionEngine",
        "train_fusion_model",
    )


def test_rl_training_task_does_not_capture_request_session() -> None:
    _assert_training_task_is_detached(
        Path(__file__).parents[1] / "src/coordinator_api/contexts/advanced_rl/services/advanced_rl/engine.py",
        "AdvancedReinforcementLearningEngine",
        "train_rl_agent",
    )


async def test_orchestrator_background_execution_uses_detached_session(
    db_session: Session, db_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_sessions = _recording_detached_factory(monkeypatch, orchestrator_module)
    captured_coros: list[Any] = []
    tasks = _capture_tasks(monkeypatch, orchestrator_module, captured_coros)
    workflow = AIAgentWorkflow(owner_id="client1", name="pin-3815", steps={"step": {}})
    db_session.add(workflow)
    db_session.commit()
    db_session.refresh(workflow)
    step = AgentStep(workflow_id=workflow.id, step_order=0, name="step", step_type="inference")
    db_session.add(step)
    db_session.commit()

    orchestrator = orchestrator_module.AIAgentOrchestrator(db_session, coordinator_client=None)  # type: ignore[arg-type]
    response = await orchestrator.execute_workflow(AgentExecutionRequest(workflow_id=workflow.id, inputs={}), "client1")
    execution_id = response.execution_id
    db_session.close()
    assert tasks
    assert captured_coros
    frame_locals = captured_coros[0].cr_frame.f_locals
    assert "self" not in frame_locals
    assert db_session not in frame_locals.values()
    await asyncio.gather(*tasks)

    assert created_sessions
    assert all(session is not db_session for session in created_sessions)
    with Session(db_engine) as verify_session:
        row = verify_session.get(AgentExecution, execution_id)
        assert row is not None
        assert row.status == AgentStatus.COMPLETED
