"""#3733 pins: edge -> market advertise must authenticate, propagate refusals,
and advertise an externally reachable endpoint.

The route ``POST /v1/market/edge-advertise`` sits behind
``require_market_api_key`` and, for non-operator callers, demands a
route-bound wallet signature. The edge previously sent neither an
``X-Api-Key`` header nor (on nodes without ``EDGE_WALLET_PRIVATE_KEY``) a
signature, then converted the resulting 401 into an HTTP 200 ``failed``
body, and advertised ``http://<host>:8111`` — the loopback bind port.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import HTTPException

import aitbc_edge.main as edge_main
import aitbc_edge.services.gpu_service as gpu_svc_mod
from aitbc_edge.config import advertised_endpoint, settings
from aitbc_edge.services.gpu_service import GPUService


class _StubGPUClient:
    profiles: list[dict[str, Any]] = [{"id": "gpu-1", "model": "RTX", "memory_gb": 8}]

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_gpu_profiles(self, *a, **kw):
        return list(self.profiles)

    async def get_miner_gpus(self, *a, **kw):
        return list(self.profiles)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {"status": "registered"}
        self.text = text or str(self._payload)

    def json(self):
        return self._payload


def _patch_profiles(monkeypatch):
    monkeypatch.setattr(gpu_svc_mod, "GPUServiceClient", _StubGPUClient)
    monkeypatch.setattr(settings, "edge_gpu_miner_id", "miner-1")


@pytest.mark.asyncio
async def test_advertise_sends_market_api_key_and_public_endpoint(monkeypatch):
    """The POST must carry X-Api-Key and the EDGE_PUBLIC_URL endpoint."""
    _patch_profiles(monkeypatch)
    monkeypatch.setattr(settings, "market_api_key", "op-key-123")
    monkeypatch.setenv("EDGE_PUBLIC_URL", "https://edge.example.net/")
    monkeypatch.delenv("EDGE_WALLET_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("AITBC_WALLET_PRIVATE_KEY", raising=False)

    seen: dict[str, Any] = {}

    async def _post(self, url, json=None, headers=None, **kw):
        seen["url"] = url
        seen["headers"] = headers
        seen["endpoint"] = json["endpoint"]
        return _FakeResponse(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)

    result = await GPUService().advertise_to_market()

    assert result["status"] == "advertised"
    assert seen["headers"] == {"X-Api-Key": "op-key-123"}
    assert seen["endpoint"] == "https://edge.example.net"
    assert seen["url"].endswith("/v1/market/edge-advertise")


@pytest.mark.asyncio
async def test_advertise_propagates_market_refusal(monkeypatch):
    """A 401/403 from the market must surface as an HTTP error, not a 200."""
    _patch_profiles(monkeypatch)
    monkeypatch.setattr(settings, "market_api_key", None)

    async def _post(self, url, json=None, headers=None, **kw):
        return _FakeResponse(401, text="missing credentials")

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)

    with pytest.raises(HTTPException) as excinfo:
        await GPUService().advertise_to_market()
    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
async def test_advertise_transport_failure_still_soft_fails(monkeypatch):
    """No response at all (market down) keeps the labelled-failure contract."""
    _patch_profiles(monkeypatch)

    async def _boom(self, *a, **kw):
        raise httpx.ConnectError("market down")

    monkeypatch.setattr(httpx.AsyncClient, "post", _boom)

    result = await GPUService().advertise_to_market()
    assert result["status"] == "failed"
    assert result["gpu_count"] == 1


def test_advertised_endpoint_prefers_public_url(monkeypatch):
    monkeypatch.setenv("EDGE_PUBLIC_URL", "https://edge.example.net/")
    assert advertised_endpoint() == "https://edge.example.net"


def test_advertised_endpoint_falls_back_to_advertise_host(monkeypatch):
    monkeypatch.delenv("EDGE_PUBLIC_URL", raising=False)
    monkeypatch.setenv("EDGE_ADVERTISE_HOST", "edge.internal")
    assert advertised_endpoint() == f"http://edge.internal:{settings.app_port}"


@pytest.mark.asyncio
async def test_register_edge_uses_public_endpoint(monkeypatch):
    """/rpc/edge/register advertises the same externally reachable URL."""
    monkeypatch.setenv("EDGE_PUBLIC_URL", "https://edge.example.net")
    captured: dict[str, Any] = {}

    class _StubRPC:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def register_edge(self, payload, timeout=10.0):
            captured.update(payload)
            return {}

    monkeypatch.setattr(edge_main, "BlockchainRPCClient", _StubRPC)

    await edge_main._register_edge_node_on_blockchain()

    assert captured["endpoint"] == "https://edge.example.net"
