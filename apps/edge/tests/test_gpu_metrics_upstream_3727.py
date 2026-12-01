"""Pins for #3727: edge /v1/gpu/{id}/metrics propagates the upstream 501.

The gpu service answers 501 for edge-gpu metrics (no writer exists). The
edge route must surface that honestly — not the global handler's blanket
500 — while genuine upstream 5xx still maps to 502.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aitbc.auth import create_access_token
from aitbc_edge.routers import gpu as gpu_router


def _token() -> str:
    return create_access_token("user-1", "client")


class _FailingGPUService:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    async def get_gpu_metrics(self, gpu_id, limit=100):
        request = httpx.Request("GET", "http://gpu.test/v1/market/edge-gpu/metrics/x")
        response = httpx.Response(self.status_code, request=request)
        raise httpx.HTTPStatusError("upstream", request=request, response=response)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(gpu_router.router, prefix="/v1/gpu")
    yield app, TestClient(app)
    app.dependency_overrides.clear()


def _get(app, tc, status_code: int):
    app.dependency_overrides[gpu_router.get_gpu_service] = lambda: _FailingGPUService(status_code)
    return tc.get("/v1/gpu/gpu-1/metrics", headers={"Authorization": f"Bearer {_token()}"})


def test_upstream_501_propagates_as_501(client):
    app, tc = client
    resp = _get(app, tc, 501)
    assert resp.status_code == 501


def test_upstream_404_propagates(client):
    app, tc = client
    resp = _get(app, tc, 404)
    assert resp.status_code == 404


def test_upstream_500_maps_to_502(client):
    app, tc = client
    resp = _get(app, tc, 500)
    assert resp.status_code == 502
