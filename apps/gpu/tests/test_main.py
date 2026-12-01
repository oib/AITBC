"""
Test GPU service main application
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Add the gpu src directory to the path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from gpu_service.domain.gpu_market import GPUArchitecture  # noqa: E402
from gpu_service.main import app, get_edge_service, require_gpu_api_key  # noqa: E402


@pytest.fixture
def client():
    """Create test client for GPU service"""
    return TestClient(app)


def test_health_check(client):
    """Test health check endpoint"""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["service"] == "gpu-service"


def test_gpu_status(client):
    """Test GPU status endpoint"""
    response = client.get("/v1/gpu/status")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "operational"
    assert data["service"] == "gpu-service"


@pytest.fixture
def profiles_client(monkeypatch):
    calls = []

    class ProfilesService:
        async def list_profiles(self, **filters):
            calls.append(filters)
            return []

    monkeypatch.setitem(app.dependency_overrides, require_gpu_api_key, lambda: {})
    monkeypatch.setitem(app.dependency_overrides, get_edge_service, ProfilesService)
    return TestClient(app, raise_server_exceptions=False), calls


def test_get_consumer_gpu_profiles(profiles_client):
    client, calls = profiles_client
    response = client.get(
        "/v1/market/edge-gpu/profiles",
        params={"architecture": "ampere", "edge_optimized": True, "min_memory_gb": 8},
    )
    assert response.status_code == 200
    assert response.json() == []
    assert calls == [{"architecture": GPUArchitecture.AMPERE, "edge_optimized": True, "min_memory_gb": 8}]
    assert calls[0]["architecture"] is GPUArchitecture.AMPERE


def test_get_consumer_gpu_profiles_rejects_unknown_architecture(profiles_client):
    client, calls = profiles_client
    response = client.get("/v1/market/edge-gpu/profiles", params={"architecture": "not-an-architecture"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "architecture"]
    assert calls == []
