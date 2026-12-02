"""#3888 (MEM-ADV-LEARNING-BOUNDS-1): AdvancedLearningService registries are bounded.

The service keeps five plain dicts — ``models``, ``learning_sessions``,
``federated_nodes``, ``meta_learning_tasks``, ``learning_analytics`` — that
grew on every create/setup/import call with no cap. The service is dormant
today, so ``_enforce_registry_caps`` applies generous ``_MAX_*`` bounds with
oldest-inserted-first eviction (the #3882 prune-on-write pattern): models
cascade-evict their 1:1 analytics row and dependent sessions so the
``self.models[session.model_id]`` lookups in the executor tasks cannot
KeyError. Pins monkeypatch the caps small rather than constructing 500
models.
"""

from __future__ import annotations

import pytest

from coordinator_api.contexts.analytics.services.ai_analytics import advanced_learning as mod
from coordinator_api.contexts.analytics.services.ai_analytics.advanced_learning import (
    AdvancedLearningService,
    FederatedNode,
    LearningType,
    MetaLearningTask,
    ModelType,
)


@pytest.fixture
def svc() -> AdvancedLearningService:
    return AdvancedLearningService({})


async def _model(svc, agent_id="agent1"):
    return await svc.create_model(agent_id, ModelType.TASK_PLANNING, LearningType.SUPERVISED)


def _fed_node(i: int) -> FederatedNode:
    return FederatedNode(
        id=f"n{i}",
        agent_id=f"a{i}",
        endpoint="http://x",
        data_size=10,
        model_version="1",
        last_sync=None,
        contribution_weight=0.5,
        bandwidth_limit=100,
        computation_limit=100,
        is_active=True,
    )


@pytest.mark.unit
async def test_models_and_analytics_capped_oldest_first(svc, monkeypatch):
    monkeypatch.setattr(mod, "_MAX_MODELS", 3)
    ids = []
    for _ in range(5):
        model = await _model(svc)
        ids.append(model.id)
    assert len(svc.models) == 3
    assert len(svc.learning_analytics) == 3
    # oldest-inserted evicted, newest retained
    assert ids[0] not in svc.models and ids[1] not in svc.models
    assert ids[4] in svc.models and ids[3] in svc.models
    # analytics is 1:1 with surviving models
    assert set(svc.learning_analytics) == set(svc.models)


@pytest.mark.unit
async def test_model_eviction_cascades_dependent_sessions(svc, monkeypatch):
    monkeypatch.setattr(mod, "_MAX_MODELS", 1)
    first = await _model(svc, "agent-old")
    session = await svc.start_learning_session(
        first.id, training_data=[{"x": 1}], validation_data=[{"x": 2}], hyperparameters={"epochs": 1}
    )
    assert session.id in svc.learning_sessions
    # second model evicts the first — its session must not be orphaned
    await _model(svc, "agent-new")
    assert first.id not in svc.models
    assert session.id not in svc.learning_sessions
    assert not [s for s in svc.learning_sessions.values() if s.model_id == first.id]


@pytest.mark.unit
async def test_learning_sessions_capped(svc, monkeypatch):
    monkeypatch.setattr(mod, "_MAX_LEARNING_SESSIONS", 2)
    model = await _model(svc)
    for _ in range(4):
        await svc.start_learning_session(
            model.id, training_data=[{"x": 1}], validation_data=[{"x": 2}], hyperparameters={"epochs": 1}
        )
    assert len(svc.learning_sessions) == 2


@pytest.mark.unit
async def test_federated_nodes_capped(svc, monkeypatch):
    monkeypatch.setattr(mod, "_MAX_FEDERATED_NODES", 3)
    model = await _model(svc)
    nodes = [_fed_node(i) for i in range(6)]
    await svc.setup_federated_learning(model.id, nodes)
    assert len(svc.federated_nodes) == 3
    # oldest-inserted nodes evicted
    assert "n0" not in svc.federated_nodes and "n5" in svc.federated_nodes


@pytest.mark.unit
async def test_meta_learning_tasks_capped_on_enforce(svc, monkeypatch):
    """The dict has no public write site today; the cap must still hold the
    moment one is added — enforce prunes direct inserts too."""
    monkeypatch.setattr(mod, "_MAX_META_LEARNING_TASKS", 2)
    for i in range(4):
        svc.meta_learning_tasks[f"t{i}"] = MetaLearningTask(
            id=f"t{i}",
            task_type="plan",
            input_features=["a"],
            output_features=["b"],
            support_set_size=1,
            query_set_size=1,
            adaptation_steps=1,
            inner_lr=0.01,
            outer_lr=0.001,
            meta_iterations=1,
        )
    svc._enforce_registry_caps()
    assert len(svc.meta_learning_tasks) == 2
    assert "t0" not in svc.meta_learning_tasks and "t3" in svc.meta_learning_tasks


@pytest.mark.unit
async def test_import_bulk_load_enforces_caps(svc, monkeypatch):
    """import_learning_data bypasses per-item writes — the single enforce at
    the end of import must bound the bulk path too."""
    monkeypatch.setattr(mod, "_MAX_MODELS", 2)
    # build a payload via export from a donor service
    donor = AdvancedLearningService({})
    for _ in range(4):
        await donor.create_model("agent1", ModelType.TASK_PLANNING, LearningType.SUPERVISED)
    payload = await donor.export_learning_data("json")
    await svc.import_learning_data(payload, "json")
    assert len(svc.models) <= 2
    assert set(svc.learning_analytics) == set(svc.models)
