"""Pins for #3727: edge GPU metrics read route answers 501 (no writer exists).

``EdgeGPUService.create_metric`` has no caller and no route, so the metrics
table can only ever be empty — the read route must say so honestly instead
of returning ``[]`` forever.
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


def test_edge_gpu_metrics_route_is_501(client) -> None:
    resp = client.get("/v1/market/edge-gpu/metrics/gpu-1")
    assert resp.status_code == 501
    assert "not implemented" in resp.json()["detail"].lower()


def test_route_source_has_no_list_metrics_call() -> None:
    import inspect

    src = inspect.getsource(main.get_edge_gpu_metrics)
    assert "list_metrics" not in src
