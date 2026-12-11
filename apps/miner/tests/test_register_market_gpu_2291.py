"""#2291: opt-in market GPU registration from the miner."""

from unittest.mock import MagicMock, patch

import production_miner
from aitbc.exceptions import NetworkError

_GPU = {"name": "RTX 4060 Ti", "memory_total": 16384}
_URL_ENV = ("MINER_MARKET_COORDINATOR_URL", "HUB_COORDINATOR_URL", "COORDINATOR_API_URL")


def _clear_url_env(monkeypatch):
    for name in _URL_ENV:
        monkeypatch.delenv(name, raising=False)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("MINER_REGISTER_GPU", raising=False)
    with patch("production_miner.AITBCHTTPClient") as c:
        assert production_miner.register_market_gpu() is None
    c.assert_not_called()


def test_registers_when_enabled(monkeypatch):
    monkeypatch.setenv("MINER_REGISTER_GPU", "1")
    monkeypatch.setenv("MINER_GPU_RESOURCE_ID", "node2-rtx4060ti")
    _clear_url_env(monkeypatch)
    client = MagicMock()
    client.post.return_value = {"gpu_id": "gpu_ab12"}
    with (
        patch("production_miner.get_gpu_info", return_value=_GPU),
        patch("production_miner.AITBCHTTPClient", return_value=client),
        patch("production_miner.hub_coordinator_url", return_value=None),
    ):
        assert production_miner.register_market_gpu() == "gpu_ab12"
    path, kwargs = client.post.call_args.args[0], client.post.call_args.kwargs
    assert path == "/v1/market/gpu/register"
    assert kwargs["json"]["gpu"]["name"] == "RTX 4060 Ti"
    assert kwargs["json"]["gpu"]["memory_gb"] == 16
    assert kwargs["json"]["gpu"]["resource_id"] == "node2-rtx4060ti"


def test_public_hub_registration_uses_coordinator_c_mount(monkeypatch):
    """#4555: bare public ``/v1/market/`` is marketplace-service, not coordinator-api."""
    monkeypatch.setenv("MINER_REGISTER_GPU", "1")
    _clear_url_env(monkeypatch)
    monkeypatch.setattr(production_miner, "COORDINATOR_URL", "https://hub.example.net")
    client = MagicMock()
    client.post.return_value = {"gpu_id": "gpu_ab12"}
    with (
        patch("production_miner.get_gpu_info", return_value=_GPU),
        patch("production_miner.AITBCHTTPClient", return_value=client) as client_cls,
        patch("production_miner.hub_coordinator_url", return_value="https://hub.example.net/c/v1"),
    ):
        assert production_miner.register_market_gpu() == "gpu_ab12"
    assert client_cls.call_args.kwargs["base_url"] == "https://hub.example.net/c"
    assert client.post.call_args.args[0] == "/v1/market/gpu/register"


def test_direct_coordinator_url_is_not_rewritten(monkeypatch):
    _clear_url_env(monkeypatch)
    monkeypatch.setattr(production_miner, "COORDINATOR_URL", "http://coordinator.internal:8203")
    with patch("production_miner.hub_coordinator_url", return_value="https://hub.example.net/c/v1"):
        assert production_miner.market_gpu_coordinator_base_url() == "http://coordinator.internal:8203"


def test_explicit_market_coordinator_url_wins_and_accepts_versioned_base(monkeypatch):
    monkeypatch.setenv("MINER_MARKET_COORDINATOR_URL", "https://hub.example.net/c/v1/")
    monkeypatch.setattr(production_miner, "COORDINATOR_URL", "http://coordinator.internal:8203")
    assert production_miner.market_gpu_coordinator_base_url() == "https://hub.example.net/c"


def test_explicit_mounted_coordinator_path_is_preserved(monkeypatch):
    _clear_url_env(monkeypatch)
    monkeypatch.setattr(production_miner, "COORDINATOR_URL", "https://hub.example.net/custom")
    with patch("production_miner.hub_coordinator_url", return_value="https://hub.example.net/c/v1"):
        assert production_miner.market_gpu_coordinator_base_url() == "https://hub.example.net/custom"


def test_no_gpu_skips(monkeypatch):
    monkeypatch.setenv("MINER_REGISTER_GPU", "1")
    with patch("production_miner.get_gpu_info", return_value=None), patch("production_miner.AITBCHTTPClient") as c:
        assert production_miner.register_market_gpu() is None
    c.assert_not_called()


def test_network_error_is_non_fatal(monkeypatch):
    monkeypatch.setenv("MINER_REGISTER_GPU", "1")
    client = MagicMock()
    client.post.side_effect = NetworkError("down")
    with (
        patch("production_miner.get_gpu_info", return_value=_GPU),
        patch("production_miner.AITBCHTTPClient", return_value=client),
    ):
        assert production_miner.register_market_gpu() is None
