"""#3482 pins — CONSISTENT_HASH picks from the current eligible list.

The old strategy built its ring once from the first call's eligible agents
and never re-checked picks: new agents never got work while unregistered,
INACTIVE, wrong-chain or over-capacity agents kept being chosen. It also
hashed the whole ``task_data`` — including the unique ``task_id`` — so the
same logical task never routed to the same agent twice.
"""

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

from agent_app.routing.agent_discovery import AgentRegistry  # noqa: E402
from agent_app.routing.load_balancer import (  # noqa: E402
    LoadBalancer,
    LoadBalancingStrategy,
    _routing_key,
)


@pytest.fixture
def balancer():
    return LoadBalancer(AgentRegistry())


def _select(balancer: LoadBalancer, agents: list[str], task_data: dict) -> str | None:
    balancer.set_strategy(LoadBalancingStrategy.CONSISTENT_HASH)
    return balancer._consistent_hash_selection(agents, task_data)


# --- pick always comes from the current eligible list ----------------------


def test_first_call_does_not_pin_the_ring(balancer):
    """The audit repro: eligible [A] then [B] — the old code kept
    returning A because the ring was never rebuilt."""
    task = {"task_type": "render", "payload": {"fps": 30}}
    assert _select(balancer, ["agent-a"], task) == "agent-a"
    assert _select(balancer, ["agent-b"], task) == "agent-b"


def test_new_agent_gets_work_after_joining(balancer):
    task = {"task_type": "render", "payload": {"fps": 30}}
    picks = {_select(balancer, ["a1", "a2"], task) for _ in range(3)}
    assert picks <= {"a1", "a2"}
    # With a third agent eligible, it must be pickable.
    wider = {"a1", "a2", "a3"}
    {_select(balancer, ["a1", "a2", "a3"], task) for _ in range(50)}
    # Rendezvous hashing: every member can win for some key; across 50
    # distinct tasks all three should appear at least once.
    all_picks = set()
    for i in range(50):
        all_picks.add(_select(balancer, ["a1", "a2", "a3"], {"task_type": "t", "n": i}))
    assert all_picks == wider


def test_dead_agent_never_picked_when_not_eligible(balancer):
    """An agent absent from the eligible list (unregistered/INACTIVE/
    wrong-chain/over-capacity) can never be returned."""
    for i in range(20):
        pick = _select(balancer, ["live-1", "live-2"], {"task_type": "t", "n": i})
        assert pick in {"live-1", "live-2"}


def test_empty_eligible_returns_none(balancer):
    assert _select(balancer, [], {"task_type": "t"}) is None


# --- stable routing key -----------------------------------------------------


def test_same_logical_task_routes_same_despite_unique_task_id(balancer):
    """The old whole-dict hash included task_id — retries never stuck."""
    base = {"task_type": "render", "payload": {"fps": 30}}
    first = _select(balancer, ["a1", "a2", "a3"], {**base, "task_id": "t-1"})
    second = _select(balancer, ["a1", "a2", "a3"], {**base, "task_id": "t-2"})
    assert first == second


def test_affinity_key_wins_over_payload(balancer):
    agents = ["a1", "a2", "a3"]
    k1 = _routing_key({"affinity_key": "buyer-7", "task_id": "x"})
    k2 = _routing_key({"affinity_key": "buyer-7", "task_id": "y", "other": 1})
    assert k1 == k2
    assert k1 == "affinity_key:buyer-7"
    # Different affinity -> (almost certainly) different pick for same agents.
    pick_a = _select(balancer, agents, {"affinity_key": "buyer-7"})
    pick_b = _select(balancer, agents, {"affinity_key": "buyer-8"})
    assert pick_a in agents and pick_b in agents


def test_volatile_keys_excluded_from_fallback_hash():
    a = _routing_key({"task_type": "t", "task_id": "1", "timestamp": "x", "payload": {"a": 1}})
    b = _routing_key({"task_type": "t", "task_id": "2", "timestamp": "y", "payload": {"a": 1}})
    assert a == b
    c = _routing_key({"task_type": "t", "payload": {"a": 2}})
    assert c != a


def test_pick_is_deterministic_for_same_inputs(balancer):
    task = {"task_type": "render", "payload": {"fps": 30}}
    agents = ["a1", "a2", "a3", "a4"]
    assert _select(balancer, agents, task) == _select(balancer, agents, task)
