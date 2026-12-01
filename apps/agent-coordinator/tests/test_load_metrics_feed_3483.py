"""#3483 pins — load-balancer metrics fed from the registry + real timings.

The audit found ``set_agent_weight``/``update_agent_metrics`` have no
callers and ``response_time`` is never passed, so LEAST_RESPONSE_TIME,
RESOURCE_BASED, WEIGHTED_ROUND_ROBIN and PREDICTIVE collapse to first-
agent or plain round-robin; cpu units disagreed between the score path
(fraction) and the resource path (percent); ``active_agents`` counted
every agent ever seen; per-agent eligibility logged at INFO per task.
"""

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

from agent_app.routing.agent_discovery import (  # noqa: E402
    AgentRegistry,
    AgentStatus,
    create_agent_info,
)
from agent_app.routing.load_balancer import (  # noqa: E402
    AgentWeight,
    LoadBalancer,
    LoadBalancingStrategy,
    LoadMetrics,
    _usage_fraction,
)


@pytest.fixture
def registry():
    return AgentRegistry()


@pytest.fixture
def balancer(registry):
    return LoadBalancer(registry)


def _add_agent(registry: AgentRegistry, agent_id: str, load_metrics: dict | None = None):
    agent = create_agent_info(
        agent_id=agent_id,
        agent_type="worker",
        capabilities=["compute"],
        services=[],
        # #3471: task eligibility now requires a deliverable http endpoint —
        # these fixtures stand in for deliverable agents.
        endpoints={"http": f"http://{agent_id}:9000"},
    )
    agent.load_metrics = load_metrics or {}
    registry.agents[agent_id] = agent
    registry._update_indexes(agent)
    return agent


# --- unit normalization ----------------------------------------------------


def test_usage_fraction_normalizes_percent_and_fraction():
    assert _usage_fraction(0.42) == pytest.approx(0.42)
    assert _usage_fraction(42.0) == pytest.approx(0.42)
    assert _usage_fraction(1.0) == pytest.approx(1.0)
    assert _usage_fraction(150.0) == pytest.approx(1.0)  # clamped
    assert _usage_fraction("abc") == 0.0
    assert _usage_fraction(None) == 0.0
    assert _usage_fraction(-5.0) == 0.0


# --- registry -> balancer feed ---------------------------------------------


@pytest.mark.asyncio
async def test_sync_feeds_registry_load_metrics(balancer, registry):
    _add_agent(registry, "a1", {"cpu_usage": 80.0, "memory_usage": 0.4})
    _add_agent(registry, "a2", {"cpu_usage": 0.1, "memory_usage": 20.0})

    agents = await registry.discover_agents({"status": AgentStatus.ACTIVE})
    balancer._sync_agent_metrics(agents)

    m1 = balancer.agent_metrics["a1"]
    assert m1.cpu_usage == pytest.approx(0.8)  # percent -> fraction
    assert m1.memory_usage == pytest.approx(0.4)
    m2 = balancer.agent_metrics["a2"]
    assert m2.cpu_usage == pytest.approx(0.1)
    assert m2.memory_usage == pytest.approx(0.2)  # percent -> fraction


@pytest.mark.asyncio
async def test_sync_preserves_balancer_owned_counters(balancer, registry):
    _add_agent(registry, "a1", {"cpu_usage": 0.5})
    balancer.agent_metrics["a1"] = LoadMetrics(pending_tasks=3, completed_tasks=7, avg_response_time=1.2)

    agents = await registry.discover_agents({"status": AgentStatus.ACTIVE})
    balancer._sync_agent_metrics(agents)

    m = balancer.agent_metrics["a1"]
    assert m.cpu_usage == pytest.approx(0.5)
    assert m.pending_tasks == 3
    assert m.completed_tasks == 7
    assert m.avg_response_time == 1.2


@pytest.mark.asyncio
async def test_sync_prunes_metrics_of_unregistered_agents(balancer, registry):
    balancer.agent_metrics["ghost"] = LoadMetrics(pending_tasks=9)
    _add_agent(registry, "a1")

    await balancer._find_eligible_agents({})

    assert "ghost" not in balancer.agent_metrics
    assert balancer.get_load_balancing_stats()["active_agents"] == 1


# --- real response time -----------------------------------------------------


@pytest.mark.asyncio
async def test_complete_task_measures_round_trip_without_response_time(balancer, registry):
    _add_agent(registry, "a1")
    _add_agent(registry, "a2")

    agent_id = await balancer.assign_task({"task_id": "t-rt", "task_type": "x"})
    assert agent_id is not None

    balancer.complete_task("t-rt", success=True)  # no response_time passed

    metrics = balancer.agent_metrics[agent_id]
    assert metrics.completed_tasks == 1
    assert metrics.avg_response_time > 0  # real assign->report elapsed


@pytest.mark.asyncio
async def test_complete_task_explicit_response_time_still_wins(balancer, registry):
    _add_agent(registry, "a1")
    agent_id = await balancer.assign_task({"task_id": "t-exp", "task_type": "x"})
    balancer.complete_task("t-exp", success=True, response_time=42.0)
    assert balancer.agent_metrics[agent_id].avg_response_time == pytest.approx(42.0)


# --- strategy behaviour ------------------------------------------------------


def test_resource_based_uses_fraction_units(balancer):
    """Both agents report fractions; the lightly-loaded one must win.
    Under the old percent math (100 - 0.9) both scored ~equal."""
    balancer.agent_metrics["busy"] = LoadMetrics(cpu_usage=0.9, memory_usage=0.9)
    balancer.agent_metrics["idle"] = LoadMetrics(cpu_usage=0.1, memory_usage=0.1)
    balancer.agent_weights["busy"] = AgentWeight(agent_id="busy", performance_score=1.0)
    balancer.agent_weights["idle"] = AgentWeight(agent_id="idle", performance_score=1.0)

    selected = balancer._resource_based_selection(["busy", "idle"])
    assert selected == "idle"


@pytest.mark.asyncio
async def test_least_response_time_end_to_end(balancer, registry):
    """After completions feed avg_response_time, the strategy picks the
    faster agent instead of collapsing to the first."""
    _add_agent(registry, "slow")
    _add_agent(registry, "fast")
    balancer.set_strategy(LoadBalancingStrategy.LEAST_RESPONSE_TIME)

    # Give 'fast' a better measured response time via completions.
    balancer.agent_metrics["fast"] = LoadMetrics(avg_response_time=0.1, completed_tasks=5)
    balancer.agent_metrics["slow"] = LoadMetrics(avg_response_time=9.0, completed_tasks=5)

    selected = await balancer.assign_task({"task_id": "t-lrt", "task_type": "x"})
    assert selected == "fast"


# --- log level ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_agent_eligibility_logs_are_debug(balancer, registry, caplog):
    import logging

    _add_agent(registry, "a1")
    with caplog.at_level(logging.DEBUG, logger="agent_app.routing.load_balancer"):
        await balancer._find_eligible_agents({})
    info_records = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert not any("eligible" in r.getMessage().lower() or "checking agent" in r.getMessage().lower() for r in info_records)
