"""AUDIT-APIGW-BRIDGE-POST-PASSTHROUGH-1 (#5060): mutating chain bridge routes
are an nginx source-IP chokepoint (``limit_except GET`` under ``/rpc/bridge/``
with a hub-only allowlist). The gateway's chain passthrough forwards the
mutating call verbatim — around the allowlist — for any caller the gateway
admits. Mirror of the escrow gate (#3082): non-GET under rpc/bridge/ must be
refused before any upstream call, reads must still proxy, and unrelated chain
writes must be unaffected.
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


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize(
    "path",
    [
        "/v2/chain/rpc/bridge/lock",
        "/v2/chain/rpc/bridge/release",
        "/v2/chain/rpc/bridge/confirm",
    ],
)
def test_v2_chain_bridge_mutations_refused_before_upstream(client, monkeypatch, method, path):
    """ATTACK: non-GET bridge writes must not pass through the gateway."""
    recorder = _RecordingClient()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)

    if method == "delete":
        resp = client.request(method.upper(), path)
    else:
        resp = getattr(client, method)(path, json={})

    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "bridge_mutation_not_proxied"
    assert recorder.calls == []


def test_bridge_reads_still_proxy(client, monkeypatch):
    """CONTROL: read-only bridge state stays proxied, matching nginx."""
    recorder = _RecordingClient()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)

    resp = client.get("/v2/chain/rpc/bridge/transfers")
    assert resp.status_code == 200
    assert recorder.calls[-1]["url"].endswith("/rpc/bridge/transfers")


def test_non_bridge_chain_writes_still_proxy(client, monkeypatch):
    """CONTROL: non-bridge chain writes are unaffected."""
    recorder = _RecordingClient()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)

    resp = client.post("/v2/chain/rpc/transactions", json={"tx": {}})
    assert resp.status_code == 200
    assert recorder.calls[-1]["method"] == "POST"
