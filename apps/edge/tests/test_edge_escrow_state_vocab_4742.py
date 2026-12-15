"""#4742 EDGE-SERVE-ESCROW-STATUS-KEY-1: the paid-compute escrow gate must
read the RPC's ``state`` vocabulary, not only ``status``.

``GET /rpc/escrow/{job_id}`` emits ``status`` from the escrow DB row
(``locked``/``released``/``refunded``) and ``state`` from the contract
lifecycle (``funded``/``job_started``/…). A verifying node that only
reconstructed the contract — no local row — answers ``status: null``, so
the old ``status == "locked"`` gate 402'd every paid edge request. The
gate now accepts the lock-held lifecycle states too.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.auth import create_access_token
from aitbc_edge.routers import serve as serve_router_mod


pytestmark = pytest.mark.usefixtures("compute_test_inventory")


BUYER = "0x" + "ab" * 20
PROVIDER = "0x" + "cd" * 20


def _token() -> str:
    return create_access_token("user-1", "client", extra_claims={"wallet": BUYER})


class _CapturingServeService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def submit_compute_request(self, gpu_id, model_name, input_data, priority="normal", **kwargs):
        self.calls.append({"gpu_id": gpu_id, **kwargs})
        return {"success": True, "request_id": "req_x", "status": "queued"}


class _StubEscrowRPC:
    """Stands in for aitbc.market.BlockchainRPCClient (imported lazily)."""

    reply: dict[str, Any] | None = None

    def __init__(self, **kwargs: Any) -> None:
        pass

    async def verify_escrow(self, job_id: str):
        return type(self).reply


@pytest.fixture
def router_env(monkeypatch):
    monkeypatch.setattr(serve_router_mod.settings, "require_payment_verification", True)
    monkeypatch.setattr(serve_router_mod.settings, "edge_escrow_provider_wallet", PROVIDER)
    monkeypatch.setattr(serve_router_mod.settings, "edge_min_escrow_ait", Decimal("1.5"))
    _StubEscrowRPC.reply = None
    monkeypatch.setattr("aitbc.market.BlockchainRPCClient", _StubEscrowRPC)
    app = FastAPI()
    app.include_router(serve_router_mod.router, prefix="/v1/serve")
    svc = _CapturingServeService()
    app.dependency_overrides[serve_router_mod.get_serve_service] = lambda: svc
    yield TestClient(app), svc
    app.dependency_overrides.clear()


def _post(client: TestClient) -> Any:
    return client.post(
        "/v1/serve/requests",
        json={"gpu_id": "g1", "model_name": "m", "input_data": {}, "job_id": "job_1"},
        headers={"Authorization": f"Bearer {_token()}"},
    )


def _reply(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "job_id": "job_1",
        "state": "funded",
        "status": None,
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": "5.0",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("state", ["funded", "job_started", "job_completed", "disputed", "locked"])
def test_lock_held_states_accepted(router_env, state):
    client, svc = router_env
    _StubEscrowRPC.reply = _reply(state=state, status=None)
    r = _post(client)
    assert r.status_code == 200, r.text
    assert svc.calls[-1]["escrow_id"] == "job_1"


@pytest.mark.parametrize("state", ["created", "resolved", "released", "refunded", "expired"])
def test_unheld_and_terminal_states_rejected(router_env, state):
    client, svc = router_env
    _StubEscrowRPC.reply = _reply(state=state, status=None)
    r = _post(client)
    assert r.status_code == 402
    assert not svc.calls


def test_db_row_status_locked_still_accepted(router_env):
    """The row-carrying path keeps working: status=locked with no state."""
    client, svc = router_env
    _StubEscrowRPC.reply = {"status": "locked", "amount": "5.0", "buyer": BUYER, "provider": PROVIDER}
    r = _post(client)
    assert r.status_code == 200, r.text


def test_db_row_status_released_rejected(router_env):
    client, svc = router_env
    _StubEscrowRPC.reply = {"status": "released", "state": "released", "amount": "5.0"}
    r = _post(client)
    assert r.status_code == 402
    assert not svc.calls


def test_player_shape_funded_null_status_accepted(router_env):
    """Exact S60 replay shape: contract-path reply, status null, funded."""
    client, svc = router_env
    _StubEscrowRPC.reply = {
        "job_id": "s60-edge-1",
        "contract_id": "escrow_13e9e1a0",
        "state": "funded",
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": "0.5",
    }
    r = _post(client)
    # amount 0.5 < edge_min_escrow_ait 1.5 -> 402 on the amount leg, NOT the
    # lock leg: proves the state gate passed (a lock-gate 402 says "not locked").
    assert r.status_code == 402
    assert "not locked" not in r.text
    assert not svc.calls
