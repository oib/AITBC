"""#3691 pins: caller-shaped request errors are 400s, not upstream failures.

A header value with a non-ASCII byte makes ``httpx.build_request`` raise
``UnicodeEncodeError`` while the gateway is still assembling the upstream
request — nothing reached the upstream. Pre-fix the catch-all counted it
via ``record_failure`` and answered 500, so five malformed requests from
one key holder opened the whole service family's breaker for every caller.
The fix answers 400, records no failure, and releases a held half-open
probe slot (the probe proved nothing about the upstream).
"""

import api_gateway.main as gateway
import pytest
from fastapi.testclient import TestClient


class _BadBuildClient:
    """httpx client stand-in whose build_request fails exactly like a
    caller-supplied non-ASCII header does in production."""

    def build_request(self, *args, **kwargs):
        raise UnicodeEncodeError("headers", "☃", 0, 1, "ordinal not in range(128)")

    async def aclose(self):
        pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(gateway, "REQUIRE_AUTH", False)
    with TestClient(gateway.app) as test_client:
        original = gateway.app.state.http_client
        gateway.app.state.http_client = _BadBuildClient()
        try:
            yield test_client
        finally:
            gateway.app.state.http_client = original


def test_malformed_request_is_400_not_upstream_failure(client, monkeypatch):
    """The route must answer 400 and never touch the breaker."""
    failures = []
    monkeypatch.setattr(gateway, "record_failure", lambda name: failures.append(name))
    # /v1/market/jobs resolves to the market service family
    resp = client.get("/v1/market/jobs")
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "bad_request"
    assert failures == []


def test_held_probe_slot_is_released(client, monkeypatch):
    """A half-open probe that dies on a caller-shaped error must not wedge
    probe_in_flight — the next request has to be able to probe again."""
    gateway.circuit_breaker_state["market"] = {
        "failures": 0,
        "last_failure_time": None,
        "is_open": False,
        "probe_in_flight": True,  # this request IS the admitted probe
    }
    monkeypatch.setattr(gateway, "record_failure", lambda n: None)

    resp = client.get("/v1/market/jobs")
    assert resp.status_code == 400
    state = gateway.circuit_breaker_state["market"]
    assert state["probe_in_flight"] is False
    assert state["failures"] == 0  # caller error is not an upstream failure
    assert state["is_open"] is False
