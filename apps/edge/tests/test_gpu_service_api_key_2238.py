"""#2238 — edge -> gpu service API key propagation and honest error surfacing."""

import httpx
import pytest
from fastapi import HTTPException

from aitbc_edge.clients.gpu_service import GPUServiceClient
from aitbc_edge.config import Settings
from aitbc_edge.routers.gpu import ScanGPUsRequest, advertise_to_market, get_gpu_listing, get_gpu_metrics, list_gpus, scan_gpus
from aitbc_edge.services import gpu_service as gpu_service_mod


@pytest.mark.asyncio
async def test_gpu_service_client_sends_api_key_header():
    """The gpu service's APIKeyAuthenticator gates scan behind X-Api-Key —
    the shared client must carry it on every request once configured."""
    async with GPUServiceClient(api_key="edge-secret") as client:
        assert client.client.headers["X-Api-Key"] == "edge-secret"


@pytest.mark.asyncio
async def test_gpu_service_client_no_header_without_key():
    async with GPUServiceClient(api_key="") as client:
        assert "X-Api-Key" not in client.client.headers


def test_gpu_service_api_key_settings_alias(monkeypatch):
    """GPU_SERVICE_API_KEY is the edge-specific name; GPU_API_KEY (the var
    aitbc-gpu itself reads) is the fallback alias."""
    monkeypatch.setenv("GPU_SERVICE_API_KEY", "svc-key")
    assert Settings().gpu_service_api_key == "svc-key"

    monkeypatch.delenv("GPU_SERVICE_API_KEY")
    monkeypatch.setenv("GPU_API_KEY", "gpu-key")
    assert Settings().gpu_service_api_key == "gpu-key"


@pytest.mark.asyncio
async def test_scan_gpus_surfaces_upstream_401_as_4xx():
    """An upstream gpu-service 401 is an edge/gpu misconfiguration, not an
    edge-internal fault — the route must not return the blanket 500."""

    class _FailingService:
        async def scan_gpus(self, miner_id: str):
            request = httpx.Request("POST", "http://localhost:8101/v1/market/edge-gpu/scan/x")
            response = httpx.Response(401, request=request)
            raise httpx.HTTPStatusError("401", request=request, response=response)

    with pytest.raises(HTTPException) as exc_info:
        await scan_gpus(None, ScanGPUsRequest(miner_id="m1"), _FailingService())
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_scan_gpus_maps_upstream_5xx_to_502():
    class _FailingService:
        async def scan_gpus(self, miner_id: str):
            request = httpx.Request("POST", "http://localhost:8101/v1/market/edge-gpu/scan/x")
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError("503", request=request, response=response)

    with pytest.raises(HTTPException) as exc_info:
        await scan_gpus(None, ScanGPUsRequest(miner_id="m1"), _FailingService())
    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "upstream", "expected"),
    [
        ("list", 401, 401),
        ("list", 403, 403),
        ("metrics", 401, 401),
        ("metrics", 503, 502),
        ("advertise", 401, 401),
        ("advertise", 503, 502),
        ("detail", 401, 401),
    ],
)
async def test_gpu_routes_map_refusal_without_using_list_mirror(monkeypatch, operation, upstream, expected):
    class RefusingClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def refuse(self, *args):
            request = httpx.Request("GET", "http://gpu.invalid/")
            response = httpx.Response(upstream, request=request, text="private upstream detail")
            response.raise_for_status()

        get_miner_gpus = get_gpu_metrics = refuse

    async def mirror(*args):
        return [{"id": "stale"}]

    monkeypatch.setattr(gpu_service_mod.settings, "edge_gpu_miner_id", "miner-1")
    monkeypatch.setattr(gpu_service_mod, "GPUServiceClient", RefusingClient)
    monkeypatch.setattr(gpu_service_mod.GPUService, "_mirrored_listings", mirror)
    service = gpu_service_mod.GPUService()
    with pytest.raises(HTTPException) as exc_info:
        if operation == "list":
            await list_gpus(None, service)
        elif operation == "metrics":
            await get_gpu_metrics(None, "gpu-1", service)
        elif operation == "detail":
            await get_gpu_listing(None, "gpu-1", service)
        else:
            await advertise_to_market(None, service)
    assert exc_info.value.status_code == expected
    assert exc_info.value.detail == f"GPU service {operation} failed (HTTP {upstream})"
