"""MINER-OFFER-UNCHANGED-GATE-1 (#4482): the pre-publish gate must skip the
CLI spawn only for offers proven unchanged (exactly one field-identical
active chain listing AND a live registry row), and fail open — spawning the
CLI as before — on every probe error or ambiguity, so a broken gate never
freezes a stale offer.
"""

from unittest.mock import Mock, patch

import pytest

import production_miner

WALLET = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
GPU = {
    "gpu_name": "NVIDIA GeForce RTX 4060 Ti",
    "gpu_device": "0",
    "gpu_uuid": "GPU-test-uuid",
    "gpu_memory_gb": 15,
    "compute_capability": "8.9",
    "gpu_model": "NVIDIA GeForce RTX 4060 Ti",
}
IPFS_GPU = {
    "gpu_name": "N/A (IPFS)",
    "gpu_device": "0",
    "gpu_uuid": "N/A",
    "gpu_memory_gb": 0,
    "compute_capability": "N/A",
    "gpu_model": "N/A",
}

WHISPER = {
    "service_type": "whisper",
    "model": "base",
    "price": "0.02",
    "unit": "per_audio_min",
    "description": "Default Whisper base",
}
FFMPEG = {
    "service_type": "ffmpeg",
    "model": "h264",
    "price": "0.002",
    "unit": "per_minute",
    "description": "Default FFmpeg transcode",
}


class FakeClient:
    """AITBCHTTPClient stand-in routing by URL fragment. A Exception value
    raises it; anything else is returned."""

    def __init__(self, routes):
        self._routes = routes

    def _route(self, url):
        for fragment, value in self._routes.items():
            if fragment in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unstubbed request: {url}")

    def get(self, url, **kw):
        return self._route(url)

    def post(self, url, **kw):
        return self._route(url)


def endpoint_for(service_type):
    return production_miner.offer_endpoints(service_type, 0, "", hub_host="hub.aitbc.example.com", shop_url=None)[0]


def listing_for(offer, gpu, endpoint, **overrides):
    row = {
        "listing_id": "tx_1",
        "seller_address": WALLET,
        "service_type": offer["service_type"],
        "model": offer["model"],
        "price": float(offer["price"]),
        "price_unit": offer["unit"],
        "description": offer["description"],
        "gpu_name": gpu["gpu_name"],
        "gpu_model": gpu["gpu_model"],
        "gpu_device": gpu["gpu_device"],
        "gpu_uuid": gpu["gpu_uuid"],
        "memory_gb": gpu["gpu_memory_gb"],
        "disk_quota_mb": 100 if offer["service_type"] == "ipfs" else None,
        "compute_capability": gpu["compute_capability"],
        "endpoint": endpoint,
        "status": "active",
    }
    row.update(overrides)
    return row


@pytest.fixture
def gate_env(monkeypatch):
    """Common seams: wallet, hub env, fixed GPU resolution, no real subprocess."""
    monkeypatch.setattr(production_miner, "MINER_WALLET_ADDRESS", WALLET)
    monkeypatch.setenv("HUB_DISCOVERY_URL", "hub.aitbc.example.com")
    monkeypatch.setattr(
        production_miner,
        "resolve_offer_gpu",
        lambda service_type, *a, **kw: (dict(IPFS_GPU) if service_type == "ipfs" else dict(GPU), []),
    )
    monkeypatch.setattr(production_miner, "_offer_backend_up", lambda service_type: True)


def install_client(monkeypatch, routes):
    monkeypatch.setattr(production_miner, "AITBCHTTPClient", lambda **kw: FakeClient(routes))


def test_all_proven_unchanged_are_dropped(gate_env, monkeypatch):
    routes = {
        "/rpc/market/listings": {
            "listings": [
                listing_for(WHISPER, GPU, endpoint_for("whisper")),
                listing_for(FFMPEG, GPU, endpoint_for("ffmpeg"), listing_id="tx_2"),
            ]
        },
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
        "/v1/market/offer/ffmpeg-h264": {"plugin_id": "ffmpeg-h264", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER, FFMPEG]) == []


def test_price_drift_keeps_candidate(gate_env, monkeypatch):
    drifted = listing_for(WHISPER, GPU, endpoint_for("whisper"), price=0.05)
    routes = {
        "/rpc/market/listings": {"listings": [drifted]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_endpoint_drift_keeps_candidate(gate_env, monkeypatch):
    drifted = listing_for(WHISPER, GPU, "https://somewhere-else.example.com/whisper")
    routes = {
        "/rpc/market/listings": {"listings": [drifted]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_missing_chain_listing_keeps_candidate(gate_env, monkeypatch):
    routes = {"/rpc/market/listings": {"listings": []}}
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_duplicate_chain_listings_keep_candidate(gate_env, monkeypatch):
    dup = listing_for(WHISPER, GPU, endpoint_for("whisper"))
    routes = {
        "/rpc/market/listings": {"listings": [dup, dict(dup, listing_id="tx_2")]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_gpu_uuid_mismatch_keeps_candidate(gate_env, monkeypatch):
    other = listing_for(WHISPER, GPU, endpoint_for("whisper"), gpu_uuid="GPU-other")
    routes = {
        "/rpc/market/listings": {"listings": [other]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_missing_registry_row_keeps_candidate_for_repair(gate_env, monkeypatch):
    """Identical chain listing but the registry probe fails — the #2954
    repair path must still run, so the candidate survives the gate."""
    routes = {
        "/rpc/market/listings": {"listings": [listing_for(WHISPER, GPU, endpoint_for("whisper"))]},
        "/v1/market/offer/whisper-base": production_miner.NetworkError("404"),
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_erroring_registry_row_keeps_candidate(gate_env, monkeypatch):
    routes = {
        "/rpc/market/listings": {"listings": [listing_for(WHISPER, GPU, endpoint_for("whisper"))]},
        "/v1/market/offer/whisper-base": {"error": "not found"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([WHISPER]) == [WHISPER]


def test_listings_probe_failure_fails_open(gate_env, monkeypatch):
    routes = {"/rpc/market/listings": production_miner.NetworkError("connection refused")}
    install_client(monkeypatch, routes)
    out = production_miner._filter_unchanged_offers([WHISPER, FFMPEG])
    assert out == [WHISPER, FFMPEG]


def test_missing_hub_env_fails_open(gate_env, monkeypatch):
    monkeypatch.delenv("HUB_DISCOVERY_URL", raising=False)
    out = production_miner._filter_unchanged_offers([WHISPER])
    assert out == [WHISPER]


def test_missing_wallet_fails_open(gate_env, monkeypatch):
    monkeypatch.setattr(production_miner, "MINER_WALLET_ADDRESS", "")
    out = production_miner._filter_unchanged_offers([WHISPER])
    assert out == [WHISPER]


def test_empty_candidates_short_circuits(gate_env):
    assert production_miner._filter_unchanged_offers([]) == []


def test_ipfs_offer_uses_stub_gpu_and_multiaddr(gate_env, monkeypatch):
    monkeypatch.setattr(production_miner, "_probe_ipfs_identity", lambda: (5002, "/ip4/10.0.0.2/tcp/4002"))
    ipfs_offer = {
        "service_type": "ipfs",
        "model": "ipfs-host",
        "price": "0.01",
        "unit": "per_day",
        "description": "Island IPFS hosting",
    }
    endpoint = production_miner.offer_endpoints(
        "ipfs", 5002, "/ip4/10.0.0.2/tcp/4002", hub_host="hub.aitbc.example.com", shop_url=None
    )[0]
    routes = {
        "/rpc/market/listings": {"listings": [listing_for(ipfs_offer, IPFS_GPU, endpoint)]},
        "/v1/market/offer/ipfs-ipfs-host": {"plugin_id": "ipfs-ipfs-host", "status": "active"},
    }
    install_client(monkeypatch, routes)
    assert production_miner._unchanged_gate([ipfs_offer]) == []


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_end_to_end_unchanged_means_zero_spawns(mock_run, gate_env, monkeypatch):
    """The integration promise: a fully unchanged cycle never starts the CLI."""
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", [dict(WHISPER)])
    routes = {
        "/rpc/market/listings": {"listings": [listing_for(WHISPER, GPU, endpoint_for("whisper"))]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)

    production_miner.publish_default_offers([])

    mock_run.assert_not_called()


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_end_to_end_drifted_offer_still_spawns(mock_run, gate_env, monkeypatch):
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", [dict(WHISPER)])
    drifted = listing_for(WHISPER, GPU, endpoint_for("whisper"), price=0.99)
    routes = {
        "/rpc/market/listings": {"listings": [drifted]},
        "/v1/market/offer/whisper-base": {"plugin_id": "whisper-base", "status": "active"},
    }
    install_client(monkeypatch, routes)
    mock_run.return_value = Mock(returncode=0, stdout="offer published tx=0xabc", stderr="")

    production_miner.publish_default_offers([])

    assert mock_run.call_count == 1


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_end_to_end_gate_failure_spawns_all(mock_run, gate_env, monkeypatch):
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", [dict(WHISPER), dict(FFMPEG)])
    routes = {"/rpc/market/listings": production_miner.NetworkError("dns failure")}
    install_client(monkeypatch, routes)
    mock_run.return_value = Mock(returncode=0, stdout="identical active offer exists, skipping", stderr="")

    production_miner.publish_default_offers([])

    assert mock_run.call_count == 2
