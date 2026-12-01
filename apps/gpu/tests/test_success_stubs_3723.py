"""Pins for #3723: success-shaped stubs answer honestly.

- PUT /v1/miners/{id}/capabilities discarded the payload → 501.
- POST /v1/market/edge-gpu/optimize/inference/{gpu_id} always said
  ``optimized: true`` → 501.
- POST /v1/miners/register handed out a ``session_token`` nothing stores or
  checks → dropped from the reply.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gpu_service import main


@pytest.fixture
def client():
    app = main.app
    app.dependency_overrides[main.require_gpu_api_key] = lambda: {"role": "gpu_admin"}
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_capabilities_update_is_501(client) -> None:
    resp = client.put("/v1/miners/miner-1/capabilities", json={"capabilities": {"x": 1}})
    assert resp.status_code == 501


def test_optimize_inference_is_501(client) -> None:
    resp = client.post(
        "/v1/market/edge-gpu/optimize/inference/gpu-1",
        json={"model_name": "m", "request_data": {}},
    )
    assert resp.status_code == 501


def test_register_has_no_session_token(client) -> None:
    resp = client.post("/v1/miners/register", json={"miner_id": "miner-pin-1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "session_token" not in body
    assert body["miner_id"] == "miner-pin-1"
    assert "gpu_count" in body


def test_dead_service_method_is_gone() -> None:
    from gpu_service.services.edge_gpu_service import EdgeGPUService

    assert not hasattr(EdgeGPUService, "optimize_inference_for_edge")
