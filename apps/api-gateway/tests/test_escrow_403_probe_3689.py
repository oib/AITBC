"""#3689 pins: the #3082 escrow-mutation 403 must not consume the half-open
probe slot.

Pre-fix order: ``check_circuit_breaker`` ran BEFORE
``_escrow_mutation_blocked``. When the breaker's timeout had elapsed, the
check granted the single probe slot (``probe_in_flight=True``); the escrow
403 then returned without ever settling it — ``probe_in_flight`` stayed
True forever and no probe was ever admitted again (breaker latched).
"""

import httpx
import pytest
from fastapi.testclient import TestClient

import api_gateway.main as gateway


@pytest.fixture(autouse=True)
def _no_auth(monkeypatch):
    monkeypatch.setattr(gateway, "REQUIRE_AUTH", False)


@pytest.fixture(autouse=True)
def _reset_breakers():
    for state in gateway.circuit_breaker_state.values():
        state["failures"] = 0
        state["is_open"] = False
        state["last_failure_time"] = None
        state["probe_in_flight"] = False


@pytest.fixture
def client():
    with TestClient(gateway.app) as test_client:
        yield test_client


class _RecordingClient:
    def __init__(self):
        self.calls: list[dict] = []

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url, **kwargs)

    async def send(self, request, stream=False):
        url, _, _query = str(request.url).partition("?")
        self.calls.append({"method": request.method, "url": url})
        return httpx.Response(200, json={"ok": True})

    async def aclose(self):
        pass


def _open_breaker(service_name: str) -> None:
    """Open the breaker past its timeout so the next check grants a probe."""
    state = gateway.circuit_breaker_state[service_name]
    state.update(
        {
            "failures": gateway.CIRCUIT_BREAKER_THRESHOLD,
            "is_open": True,
            "last_failure_time": 0.0,  # monotonic() - 0 > TIMEOUT
            "probe_in_flight": False,
        }
    )


def test_v1_escrow_403_does_not_leak_probe_slot(client, monkeypatch):
    recorder = _RecordingClient()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)
    _open_breaker("escrow")

    resp = client.post("/v1/escrow/create", json={})
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "escrow_mutation_not_proxied"
    # The refused request must not have consumed the probe slot.
    assert gateway.circuit_breaker_state["escrow"]["probe_in_flight"] is False

    # A normal escrow read is then admitted as the half-open probe.
    resp = client.get("/v1/escrow/job-1")
    assert resp.status_code == 200
    assert recorder.calls and recorder.calls[-1]["url"].endswith("/rpc/escrow/job-1")
    # Probe succeeded → breaker closed.
    assert gateway.circuit_breaker_state["escrow"]["is_open"] is False


def test_v2_chain_escrow_403_does_not_leak_probe_slot(client, monkeypatch):
    recorder = _RecordingClient()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)
    _open_breaker("chain")

    resp = client.post("/v2/chain/rpc/escrow/create", json={})
    assert resp.status_code == 403
    assert gateway.circuit_breaker_state["chain"]["probe_in_flight"] is False

    resp = client.get("/v2/chain/rpc/escrow/job-1")
    assert resp.status_code == 200
    assert recorder.calls and recorder.calls[-1]["url"].endswith("/rpc/escrow/job-1")
    assert gateway.circuit_breaker_state["chain"]["is_open"] is False
