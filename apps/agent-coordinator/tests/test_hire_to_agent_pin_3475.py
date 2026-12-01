"""#3475: a hire's named provider must pin routing — no leak to random agents.

Before the fix ``assign_task`` ignored ``task_data.to_agent`` and the escrow
payee (``payment.agent``): a hired paid task's ``task_data`` (payload CID,
buyer agent, model) was POSTed to whichever ACTIVE agent was least loaded —
a data leak to any registrant and an assignment record naming the wrong
agent. These pins cover:

* ``to_agent`` is a hard filter — only that agent may be assigned, and only
  when it is still eligible (ACTIVE + capacity).
* ``payment.agent`` (the escrow payee wallet) is a hard filter too — only an
  agent whose ``identity_address`` binding matches the payee may receive
  the task, so an unpaid-for or wrongly-bound agent never sees the data.
* ``POST /v1/tasks/submit`` fails fast (400, before any escrow) when
  ``to_agent`` is unregistered or its bound wallet contradicts the payee.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.routing.agent_discovery import AgentInfo, AgentRegistry, AgentStatus, AgentType  # noqa: E402
from agent_app.routing.load_balancer import LoadBalancer  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

WALLET_A = "0x" + "aa" * 20
WALLET_B = "0x" + "bb" * 20
WALLET_C = "0x" + "cc" * 20


def _agent(agent_id: str, identity: str | None = None) -> AgentInfo:
    now = datetime.now(UTC)
    return AgentInfo(
        agent_id=agent_id,
        agent_type=AgentType.WORKER,
        status=AgentStatus.ACTIVE,
        capabilities=[],
        services=[],
        endpoints={"http": f"http://{agent_id}:9000"},
        metadata={},
        last_heartbeat=now,
        registration_time=now,
        identity_address=identity,
    )


def _registry(*agents: AgentInfo) -> AgentRegistry:
    registry = AgentRegistry()
    for agent in agents:
        registry.agents[agent.agent_id] = agent
    return registry


class TestHirePinInBalancer:
    async def test_to_agent_pins_assignment(self) -> None:
        registry = _registry(_agent("agent-a"), _agent("agent-b"))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-pin", "to_agent": "agent-b"})
        assert picked == "agent-b"

    async def test_to_agent_ineligible_fails(self) -> None:
        registry = _registry(_agent("agent-a"), _agent("agent-b"))
        registry.agents["agent-b"].status = AgentStatus.INACTIVE
        lb = LoadBalancer(registry=registry)
        assert await lb.assign_task({"task_id": "t-pin-dead", "to_agent": "agent-b"}) is None

    async def test_to_agent_unknown_fails(self) -> None:
        registry = _registry(_agent("agent-a"))
        lb = LoadBalancer(registry=registry)
        assert await lb.assign_task({"task_id": "t-pin-ghost", "to_agent": "agent-ghost"}) is None

    async def test_payout_agent_pins_to_bound_wallet(self) -> None:
        registry = _registry(_agent("agent-a", WALLET_A), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-pay"}, payout_agent=WALLET_B)
        assert picked == "agent-b"

    async def test_payout_agent_case_insensitive(self) -> None:
        registry = _registry(_agent("agent-a", WALLET_A), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-pay-case"}, payout_agent=WALLET_B.upper().replace("0X", "0x"))
        assert picked == "agent-b"

    async def test_payout_agent_without_binding_never_matches(self) -> None:
        registry = _registry(_agent("agent-a"), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-pay-nobind"}, payout_agent=WALLET_A)
        # agent-a has no identity binding; agent-b is bound to a different
        # wallet — nobody may take a task paid to WALLET_A.
        assert picked is None

    async def test_to_agent_and_payee_must_agree(self) -> None:
        registry = _registry(_agent("agent-a", WALLET_A), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-mismatch", "to_agent": "agent-a"}, payout_agent=WALLET_B)
        assert picked is None

    async def test_to_agent_and_payee_agree(self) -> None:
        registry = _registry(_agent("agent-a", WALLET_A), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-agree", "to_agent": "agent-b"}, payout_agent=WALLET_B)
        assert picked == "agent-b"

    async def test_unpinned_task_unaffected(self) -> None:
        registry = _registry(_agent("agent-a", WALLET_A), _agent("agent-b", WALLET_B))
        lb = LoadBalancer(registry=registry)
        picked = await lb.assign_task({"task_id": "t-free"})
        assert picked in {"agent-a", "agent-b"}


def _register_sync(registry: AgentRegistry, agent: AgentInfo) -> None:
    registry.agents[agent.agent_id] = agent


@pytest.fixture
def route_state(monkeypatch):
    registry = AgentRegistry()
    state.agent_registry = registry
    state.task_distributor = MagicMock()
    state.task_distributor.submit_task = AsyncMock(return_value=True)
    state.payment_escrow = None
    state.escrow_rpc = None
    state.load_balancer = MagicMock()
    yield state, registry
    state.agent_registry = None
    state.task_distributor = None
    state.payment_escrow = None
    state.escrow_rpc = None
    state.load_balancer = None


@pytest.fixture
def client(route_state, monkeypatch):
    monkeypatch.setattr(tasks_router.settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(tasks_router.settings, "task_payment_escrow_enabled", False)
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", route_state[0])
    return TestClient(app)


def _body(task_id: str, to_agent: str | None = None, payee: str | None = None) -> dict:
    task_data: dict = {"task_id": task_id, "task_type": "test"}
    if to_agent is not None:
        task_data["to_agent"] = to_agent
    body: dict = {"task_data": task_data, "priority": "normal"}
    if payee is not None:
        body["payment"] = {"requester": "0xBuyer", "agent": payee, "amount": 100}
    return body


class TestSubmitHireValidation:
    def test_unknown_to_agent_400_before_escrow(self, client, route_state):
        resp = client.post("/v1/tasks/submit", json=_body("t-ghost", to_agent="agent-ghost"))
        assert resp.status_code == 400
        assert "not a registered agent" in resp.json()["detail"]
        route_state[0].task_distributor.submit_task.assert_not_called()

    def test_payee_contradicts_bound_identity_400(self, client, route_state):
        _register_sync(route_state[1], _agent("agent-a", WALLET_A))
        resp = client.post(
            "/v1/tasks/submit",
            json=_body("atask_mismatch_route", to_agent="agent-a", payee=WALLET_B),
        )
        assert resp.status_code == 400
        assert "different payout wallet" in resp.json()["detail"]
        route_state[0].task_distributor.submit_task.assert_not_called()

    def test_consistent_hire_passes_payee_through(self, client, route_state):
        _register_sync(route_state[1], _agent("agent-a", WALLET_A))
        resp = client.post(
            "/v1/tasks/submit",
            json=_body("atask_ok_route", to_agent="agent-a", payee=WALLET_A),
        )
        assert resp.status_code == 200, resp.text
        call = route_state[0].task_distributor.submit_task.await_args
        assert call.kwargs["payout_agent"] == WALLET_A
        assert call.args[0]["to_agent"] == "agent-a"

    def test_unbound_agent_with_payee_still_routes(self, client, route_state):
        """No identity binding → nothing to contradict; the pin still applies."""
        _register_sync(route_state[1], _agent("agent-a"))
        resp = client.post(
            "/v1/tasks/submit",
            json=_body("atask_unbound", to_agent="agent-a", payee=WALLET_A),
        )
        assert resp.status_code == 200, resp.text
        assert route_state[0].task_distributor.submit_task.await_args.kwargs["payout_agent"] == WALLET_A

    def test_no_to_agent_still_passes_payee(self, client, route_state):
        resp = client.post("/v1/tasks/submit", json=_body("atask_nopin", payee=WALLET_C))
        assert resp.status_code == 200, resp.text
        assert route_state[0].task_distributor.submit_task.await_args.kwargs["payout_agent"] == WALLET_C
