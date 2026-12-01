"""#3458: the global 404 handler must not flatten route-raised details.

``@app.exception_handler(404)`` is a Starlette *status* handler — it fires for
unmatched paths AND for every ``HTTPException(404, detail=...)`` a route raises
("Agent not found", "Message X not found", "register it first"). Before the fix
every one of those came back as the generic ``Resource not found`` envelope in
a different schema than every other HTTPException response (``{"detail": ...}``).

These pins drive the production ``register_exception_handlers`` wiring.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.exceptions import register_exception_handlers  # noqa: E402


@pytest.fixture
def client():
    app = FastAPI()

    @app.get("/v1/agents/{agent_id}")
    def get_agent(agent_id: str):
        raise HTTPException(status_code=404, detail="Agent not found")

    @app.get("/v1/structured")
    def structured():
        raise HTTPException(status_code=404, detail={"reason": "gone", "retryable": False})

    register_exception_handlers(app)
    return TestClient(app)


def test_route_raised_404_keeps_detail(client):
    resp = client.get("/v1/agents/nope")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Agent not found"}


def test_route_raised_404_preserves_non_string_detail(client):
    resp = client.get("/v1/structured")
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"reason": "gone", "retryable": False}}


def test_unmatched_route_keeps_generic_envelope(client):
    resp = client.get("/no-such-route")
    assert resp.status_code == 404
    body = resp.json()
    assert body["status"] == "error"
    assert body["message"] == "Resource not found"
    assert "detail" not in body
    assert "timestamp" in body
