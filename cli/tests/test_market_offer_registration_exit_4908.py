"""CLI-MARKET-OFFER-EXIT0-1 (#4908): ``aitbc market offer`` must exit
non-zero when the market-service registration is refused.

The on-chain GPU_MARKET listing and the ``POST /v1/market/offer`` registry
row are separate writes (#2954). A refused registration used to leave the
command at rc=0 with only the ``market-registration: FAILED`` marker —
players and scripts saw success for a half-published offer (Game 3 S26:
registry 403 ``belongs to provider``, rc=0). The command now exits 1 on
either registration path (fresh publish and identical-listing repair);
the miner classifies the marker before the rc so the consumed nonce slot
still counts as landed (test_market_offer_auth_3083.py).
"""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.offers as offers_mod
from aitbc.exceptions import NetworkError
from aitbc_cli.commands.market import market

_WALLET = "0x4A5b00000000000000000000000000000000B5D2"
_CHAIN_OFFER_ID = "sw_offer_20261121215912_49d92c3c"
_GPU = {
    "gpu_name": "RTX 4090",
    "gpu_model": "RTX 4090",
    "gpu_device": "0",
    "gpu_uuid": "GPU-UUID-1",
    "gpu_memory_gb": 24,
    "compute_capability": "8.9",
}
_PUBLIC_ENDPOINT = "https://node.example/whisper"
_LOCAL_ENDPOINT = "http://localhost:8110"
_DESCRIPTION = "whisper — base at 0.5 AIT/per_audio_min"

_IDENTICAL_LISTING = {
    "listing_id": "tx_9",
    "seller_address": _WALLET,
    "service_type": "whisper",
    "model": "base",
    "gpu_uuid": "GPU-UUID-1",
    "price": 0.5,
    "price_unit": "per_audio_min",
    "description": _DESCRIPTION,
    "gpu_name": "RTX 4090",
    "gpu_model": "RTX 4090",
    "gpu_device": "0",
    "memory_gb": 24,
    "disk_quota_mb": None,
    "compute_capability": "8.9",
    "endpoint": _PUBLIC_ENDPOINT,
}

_MATCH_ITEM = {
    "listing_id": "tx_9",
    "offer_tx_hash": "0xofferTxHash",
    "seller": _WALLET,
    "service_type": "whisper",
    "model": "base",
    "gpu_uuid": "GPU-UUID-1",
}

_OFFER_ARGS = [
    "offer",
    "--service-type",
    "whisper",
    "--model-or-variant",
    "base",
    "--price",
    "0.5",
    "--unit",
    "per_audio_min",
]


class _Router:
    """Path → payload (or exception) for GET/POST; recorded calls."""

    def __init__(self):
        self.get_routes: dict[str, object] = {}
        self.post_routes: dict[str, object] = {}
        self.posts: list[tuple[str, dict]] = []

    def get(self, path, params=None):
        route = self.get_routes.get(path, {})
        if isinstance(route, Exception):
            raise route
        return route

    def post(self, path, json=None, **kwargs):
        self.posts.append((path, json or {}))
        route = self.post_routes.get(path, {})
        if isinstance(route, Exception):
            raise route
        return route


class _FakeClient:
    """Duck-typed AITBCHTTPClient bound to a shared router."""

    def __init__(self, router, base_url, *args, **kwargs):
        self._router = router
        self.base_url = base_url

    def get(self, path, params=None, **kwargs):
        return self._router.get(path, params=params)

    def get_json(self, path, params=None, **kwargs):
        return self._router.get(path, params=params)

    def post(self, path, json=None, **kwargs):
        return self._router.post(path, json=json, **kwargs)

    def delete(self, path, **kwargs):
        return {}

    def close(self):
        pass


@pytest.fixture
def router():
    return _Router()


@pytest.fixture
def runner():
    return CliRunner()


def _patch_offer(monkeypatch, router):
    """Wire `market offer`'s collaborators to hermetic fakes."""
    monkeypatch.setattr(offers_mod, "AITBCHTTPClient", lambda *a, **kw: _FakeClient(router, *a, **kw))
    monkeypatch.setattr(offers_mod, "get_market_wallet", lambda *a, **kw: (_WALLET, "0xpriv", "test"))
    monkeypatch.setattr(
        offers_mod,
        "get_config",
        lambda *a, **kw: SimpleNamespace(hub_discovery_url="http://hub", market_service_url=""),
    )
    monkeypatch.setattr(offers_mod, "get_chain_id", lambda *a, **kw: "ait-test")
    monkeypatch.setattr(offers_mod, "get_island_id", lambda *a, **kw: "island-1")
    monkeypatch.setattr(offers_mod, "_resolve_offer_gpu", lambda *a, **kw: dict(_GPU))
    monkeypatch.setattr(offers_mod, "_verify_offer_service", lambda *a, **kw: (0, ""))
    monkeypatch.setattr(offers_mod, "_offer_endpoints", lambda *a, **kw: (_PUBLIC_ENDPOINT, _LOCAL_ENDPOINT))
    monkeypatch.setattr(offers_mod, "get_next_nonce", lambda *a, **kw: 7)
    monkeypatch.setattr(offers_mod, "sign_transaction_data", lambda *a, **kw: "deadbeef")
    monkeypatch.setattr(offers_mod, "_resolve_market_api_key", lambda *a, **kw: "test-key")


def _all_output(result) -> str:
    return f"{result.output}{getattr(result, 'stderr', '') or ''}"


def _fresh_publish_routes(router, registration):
    """No existing listings → fresh publish; registration POST answers
    ``registration`` (payload dict or exception)."""
    router.get_routes.update(
        {
            "/rpc/market/listings": {"listings": [], "total": 0},
            "/rpc/mempool?limit=100": {},
        }
    )
    router.post_routes["/rpc/transactions/market"] = {"tx_hash": "0xnew"}
    router.post_routes["/v1/market/offer"] = registration


def _identical_routes(router, registry_probe):
    """Chain says identical; registry probe answers ``registry_probe``."""
    router.get_routes.update(
        {
            "/rpc/market/listings": {"listings": [dict(_IDENTICAL_LISTING)], "total": 1},
            "/rpc/transactions/market/match": {"matches": [dict(_MATCH_ITEM)], "total": 1},
            "/rpc/transaction/0xofferTxHash": {
                "tx_hash": "0xofferTxHash",
                "payload": json.dumps({"action": "software_offer", "offer_id": _CHAIN_OFFER_ID}),
            },
            "/v1/market/offer/whisper-base": registry_probe,
        }
    )


@pytest.mark.unit
def test_refused_registration_exits_nonzero(runner, monkeypatch, router):
    """Fresh publish + refused registry POST → rc=1, marker printed, and the
    on-chain tx was still submitted (partial success is still a failure)."""
    _patch_offer(monkeypatch, router)
    _fresh_publish_routes(router, NetworkError("POST request failed: 403 Forbidden"))

    result = runner.invoke(market, _OFFER_ARGS, obj={})

    assert result.exit_code == 1, _all_output(result)
    assert "market-registration: FAILED" in _all_output(result)
    assert "Software offer listed on market!" in _all_output(result)
    assert any(path == "/rpc/transactions/market" for path, _ in router.posts)


@pytest.mark.unit
def test_successful_registration_exits_zero(runner, monkeypatch, router):
    """Control: accepted registry POST → rc=0, no FAILED marker."""
    _patch_offer(monkeypatch, router)
    _fresh_publish_routes(router, {"plugin_id": "whisper-base"})

    result = runner.invoke(market, _OFFER_ARGS, obj={})

    assert result.exit_code == 0, _all_output(result)
    assert "market-registration: FAILED" not in _all_output(result)


@pytest.mark.unit
def test_refused_repair_registration_exits_nonzero(runner, monkeypatch, router):
    """Identical-listing repair path: registry row missing (404 probe) and the
    repair POST refused → rc=1 with the marker."""
    _patch_offer(monkeypatch, router)
    _identical_routes(
        router,
        NetworkError("GET request failed: 404 Client Error: Not Found for url: https://hub/v1/market/offer/whisper-base"),
    )
    router.post_routes["/v1/market/offer"] = NetworkError("POST request failed: 403 Forbidden")

    result = runner.invoke(market, _OFFER_ARGS, obj={})

    assert result.exit_code == 1, _all_output(result)
    assert "market-registration: FAILED" in _all_output(result)
    registrations = [body for path, body in router.posts if path == "/v1/market/offer"]
    assert len(registrations) == 1
    assert registrations[0]["offer_id"] == _CHAIN_OFFER_ID


@pytest.mark.unit
def test_identical_listing_registry_row_present_exits_zero(runner, monkeypatch, router):
    """Control: identical listing with a live registry row → rc=0 'skipping',
    no registration attempted, no marker."""
    _patch_offer(monkeypatch, router)
    _identical_routes(router, {"plugin_id": "whisper-base", "service_type": "whisper", "status": "active"})

    result = runner.invoke(market, _OFFER_ARGS, obj={})

    assert result.exit_code == 0, _all_output(result)
    assert "market-registration: FAILED" not in _all_output(result)
    assert "skipping" in _all_output(result)
    assert router.posts == []
