"""#3425 pins: ``X-Agent-*`` signatures bind method + path + body + audience.

Before the fix the claim covered only ``{agent_id, timestamp, nonce}`` — a
captured header set replayed against *any* endpoint inside the skew window.
These pins mint headers for one request and present them against another;
every cross-binding case must now fail authentication (401), while the
correctly-bound request still succeeds.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
# (helpers/fixtures reused)

from tests import test_phase_c_auth as _tpc  # noqa: F401
from tests.test_phase_c_auth import (  # noqa: F401
    ACCOUNT,
    _register_bound,
    _signed_headers,
)


@pytest.fixture
def registry():
    return _tpc.registry.__wrapped__()


@pytest.fixture
def fake_state(registry):
    return _tpc.fake_state.__wrapped__(registry)


@pytest.fixture
def client(monkeypatch, fake_state):
    return _tpc.client.__wrapped__(monkeypatch, fake_state)


@pytest.fixture
def enforce(client, monkeypatch):
    monkeypatch.setattr(_tpc.settings, "agent_msg_signature_mode", "enforce")
    return client


def _compact(obj) -> str:
    """httpx/TestClient ``json=`` wire bytes."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class TestMethodBinding:
    def test_get_headers_rejected_on_post(self, enforce, fake_state):
        """Headers minted for GET /v1/agents/discover cannot POST it."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        fake_state.agent_registry.discover_agents = AsyncMock(return_value=[])
        headers = _signed_headers("agent-1", ACCOUNT, method="GET", path="/v1/agents/discover")
        resp = enforce.post("/v1/agents/discover", json={"status": "active"}, headers=headers)
        assert resp.status_code == 401, resp.text

    def test_post_headers_rejected_on_get(self, enforce):
        """Headers minted for POST cannot be replayed as GET on the same path."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        headers = _signed_headers(
            "agent-1", ACCOUNT, method="POST", path="/v1/agents/discover", body=_compact({"status": "active"})
        )
        resp = enforce.get("/v1/agents/discover", headers=headers)
        assert resp.status_code == 401, resp.text


class TestPathBinding:
    def test_headers_for_agent_1_rejected_on_agent_2(self, enforce):
        """A signature over /v1/agents/agent-1 does not authenticate /v1/agents/agent-2."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        _register_bound(enforce, "agent-2", ACCOUNT)
        headers = _signed_headers("agent-1", ACCOUNT, path="/v1/agents/agent-1")
        resp = enforce.get("/v1/agents/agent-2", headers=headers)
        assert resp.status_code == 401, resp.text

    def test_inbox_headers_rejected_on_status_route(self, enforce):
        """Same principal, different route — still a different claim."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        headers = _signed_headers("agent-1", ACCOUNT, path="/api/v1/agent/messages/inbox")
        resp = enforce.get("/v1/agents/agent-1", headers=headers)
        assert resp.status_code == 401, resp.text


class TestBodyBinding:
    def test_signed_body_a_rejected_with_body_b(self, enforce, fake_state):
        """Mutating the JSON payload invalidates the signature."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        fake_state.agent_registry.discover_agents = AsyncMock(return_value=[])
        headers = _signed_headers(
            "agent-1",
            ACCOUNT,
            method="POST",
            path="/v1/agents/discover",
            body=_compact({"status": "active"}),
        )
        resp = enforce.post("/v1/agents/discover", json={"status": "inactive"}, headers=headers)
        assert resp.status_code == 401, resp.text

    def test_bodyless_signature_rejected_when_body_present(self, enforce, fake_state):
        """A GET-minted (empty-body) signature cannot carry a POST payload."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        fake_state.agent_registry.discover_agents = AsyncMock(return_value=[])
        headers = _signed_headers("agent-1", ACCOUNT, method="POST", path="/v1/agents/discover")
        resp = enforce.post("/v1/agents/discover", json={"status": "active"}, headers=headers)
        assert resp.status_code == 401, resp.text


class TestBoundRequestStillWorks:
    def test_correctly_bound_post_accepted(self, enforce, fake_state):
        """Guard: the exact signed request authenticates and reaches the handler."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        fake_state.agent_registry.discover_agents = AsyncMock(return_value=[])
        payload = {"status": "active", "limit": 10}
        headers = _signed_headers("agent-1", ACCOUNT, method="POST", path="/v1/agents/discover", body=_compact(payload))
        resp = enforce.post("/v1/agents/discover", json=payload, headers=headers)
        assert resp.status_code == 200, resp.text

    def test_same_headers_replay_still_rejected(self, enforce, fake_state):
        """Guard: nonce dedup still rejects a verbatim replay of the bound request."""
        _register_bound(enforce, "agent-1", ACCOUNT)
        fake_state.agent_registry.discover_agents = AsyncMock(return_value=[])
        headers = _signed_headers("agent-1", ACCOUNT, path="/v1/agents/agent-1")
        assert enforce.get("/v1/agents/agent-1", headers=headers).status_code == 200
        assert enforce.get("/v1/agents/agent-1", headers=headers).status_code == 401
