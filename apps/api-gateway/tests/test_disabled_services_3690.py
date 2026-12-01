"""#3690: GATEWAY_DISABLED_SERVICES trims families a node does not run.

node2's gateway routed market/coordinator/exchange/agent-coordinator/
pool-hub to loopback defaults where nothing has listened since the
October teardown, and GATEWAY_REQUIRED_SERVICES kept /ready at 503
forever. A deployment can now disable whole families — a name covers
itself and every ``<name>-*`` child — so /services, /v2, the v1 matcher,
the v2 qualifier and /ready all agree on the trimmed surface.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

import api_gateway.main as gateway


class _Recorder:
    """Minimal stand-in for app.state.http_client (records URL, returns 200)."""

    def __init__(self, status_code: int = 200):
        self.calls: list[str] = []
        self.status_code = status_code

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url, **kwargs)

    async def send(self, request, stream=False):
        self.calls.append(str(request.url))
        return httpx.Response(self.status_code, json={"ok": True})

    async def get(self, url, **kwargs):
        self.calls.append(url)
        return httpx.Response(self.status_code, json={"ok": True})

    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def _no_auth(monkeypatch):
    monkeypatch.setattr(gateway, "REQUIRE_AUTH", False)
    monkeypatch.delenv("GATEWAY_DISABLED_SERVICES", raising=False)


@pytest.fixture
def client():
    with TestClient(gateway.app) as test_client:
        yield test_client


def _use_recorder(monkeypatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(gateway.app.state, "http_client", recorder)
    return recorder


def test_disabled_family_is_not_advertised(client, monkeypatch):
    monkeypatch.setenv("GATEWAY_DISABLED_SERVICES", "market,coordinator,exchange,pool-hub")
    services = client.get("/services").json()
    assert not any(name == "market" or name.startswith("market-") for name in services)
    assert "coordinator" not in services and "exchange" not in services and "pool-hub" not in services
    # neighbours stay advertised
    assert "trading" in services and "explorer" in services

    v2 = client.get("/v2").json()["services"]
    assert "market" not in v2 and "coordinator" not in v2 and "chain" in v2


def test_disabled_family_does_not_proxy_v1(client, monkeypatch):
    recorder = _use_recorder(monkeypatch)
    monkeypatch.setenv("GATEWAY_DISABLED_SERVICES", "market")
    # 'market' prefix-disables the whole family: the generic entry AND the
    # coordinator-owned market-* subfamilies.
    assert client.get("/v1/market/offers").status_code == 404
    assert client.get("/v1/market/gpu/providers").status_code == 404
    # 'marketplace' is a separate family — not caught by the 'market' prefix.
    resp = client.get("/v1/marketplace/offers")
    assert resp.status_code == 200
    assert recorder.calls, "enabled family must still proxy"


def test_disabled_qualifier_does_not_proxy_v2(client, monkeypatch):
    recorder = _use_recorder(monkeypatch)
    monkeypatch.setenv("GATEWAY_DISABLED_SERVICES", "market")
    assert client.get("/v2/market/v1/market/offers").status_code == 404
    assert client.get("/v2/trading/v1/blocks").status_code == 200
    assert any("trading" in url or ":8104" in url for url in recorder.calls)


def test_required_but_disabled_fails_ready_closed(client, monkeypatch):
    """Requiring a disabled family is a contradiction — /ready must 503,
    naming it, rather than silently passing."""
    monkeypatch.setenv("GATEWAY_DISABLED_SERVICES", "market")
    monkeypatch.setenv("GATEWAY_REQUIRED_SERVICES", "market,trading")
    monkeypatch.setattr(gateway.app.state, "http_client", _Recorder())
    resp = client.get("/ready")
    assert resp.status_code == 503
    assert "market" in resp.json()["failed"]


def test_trimmed_required_set_is_ready(client, monkeypatch):
    """The node2 shape: only the families the node runs are required."""
    monkeypatch.setenv(
        "GATEWAY_DISABLED_SERVICES", "market,marketplace,coordinator,exchange,agent-coordinator,agent,pool-hub,plugin"
    )
    monkeypatch.setenv("GATEWAY_REQUIRED_SERVICES", "chain,governance,trading,explorer")
    monkeypatch.setattr(gateway.app.state, "http_client", _Recorder())
    resp = client.get("/ready")
    assert resp.status_code == 200, resp.text
