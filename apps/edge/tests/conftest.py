import pytest


@pytest.fixture(autouse=True)
def _reset_edge_clients():
    """Reset any module-level client state between tests."""
    yield


@pytest.fixture
def compute_test_inventory(monkeypatch):
    from aitbc_edge.services.gpu_service import GPUService

    async def lookup(self, gpu_id):
        return {"id": gpu_id} if gpu_id in {"g1", "gpu-1", "gpu-2"} else None

    monkeypatch.setattr(GPUService, "get_gpu_listing", lookup)
