"""Pin for #3257: GOVERNANCE_READ_ONLY turns a standby instance into a replica.

The fleet ran five unrelated governance databases — one per host — so a
vote cast on a follower landed in state the canonical executor (hub)
never reads. ``GOVERNANCE_READ_ONLY=true`` makes every mutating route
answer 503 while reads stay live, and disables the proposal-expiry sweep
so the replica performs no writes at all.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from governance_service.config import settings
from governance_service.main import app

WRITE_PATHS = [
    "/v1/governance/profiles",
    "/v1/governance/proposals",
    "/v1/governance/votes",
    "/v1/transactions",
    "/v1/governance/stake",
    "/v1/governance/delegate",
    "/v1/governance/proposals/p1/close",
    "/v1/governance/proposals/p1/execute",
    "/v1/governance/proposals/p1/propagate",
    "/v1/governance/proposals/p1/aggregate-votes",
    "/v1/governance/proposals/p1/execute-cross-chain",
]


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def read_only(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "read_only", True)
    return settings


def test_write_routes_503_when_read_only(client: TestClient, read_only) -> None:
    for path in WRITE_PATHS:
        resp = client.post(path, json={})
        assert resp.status_code == 503, f"{path}: {resp.status_code}"
        assert "read-only" in resp.json()["detail"]


def test_read_routes_still_serve_when_read_only(client: TestClient, read_only) -> None:
    for path in ("/health", "/ready", "/v1/governance/proposals", "/v1/governance/params"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path}: {resp.status_code}"


def test_writes_unaffected_when_not_read_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "read_only", False)
    # Empty body fails validation (422), not the read-only gate — proving the
    # 503 above came from the flag, not from a blanket POST block.
    resp = client.post("/v1/governance/proposals", json={})
    assert resp.status_code != 503
