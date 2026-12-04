"""#3984 pins: shop-dashboard GPU reads honor the configured shop URL and
connection-refused sections fail the command instead of exiting 0."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import aitbc_cli.commands.dashboard as dashboard_mod
from aitbc.network.client import set_trusted_api_key_hosts
from aitbc_cli.config import CLIConfig, _register_trusted_api_key_hosts


def _config(**overrides: Any) -> Any:
    values = {
        "gpu_service_url": "http://localhost:8101",
        "gpu_api_key": None,
        "shop_url": None,
        "edge_api_host": "localhost",
        "edge_api_port": 8111,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _ctx() -> Any:
    return cast(Any, SimpleNamespace(obj={"config": _config(), "api_key": None}))


class _Client:
    instances: list[dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any):
        type(self).instances.append(kwargs)


@pytest.fixture(autouse=True)
def _reset():
    dashboard_mod._reset_section_failures()
    set_trusted_api_key_hosts(None)
    _Client.instances = []
    yield
    dashboard_mod._reset_section_failures()
    set_trusted_api_key_hosts(None)


def _spy_safe_get(monkeypatch, payload: Any) -> list[str]:
    paths: list[str] = []

    def fake_safe_get(client: Any, path: str, params: dict | None = None, section: str | None = None):
        paths.append(path)
        return payload

    monkeypatch.setattr(dashboard_mod, "_safe_get", fake_safe_get)
    return paths


def test_shop_url_drives_remote_gpu_inventory(monkeypatch):
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(dashboard_mod, "_shop_edge_auth_headers", lambda ctx: {"Authorization": "Bearer tok"})
    paths = _spy_safe_get(monkeypatch, {"gpus": [{"model": "RTX 4060 Ti", "memory_gb": 16}]})
    config = _config(shop_url="http://shop.test")

    rows = dashboard_mod._shop_gpus(_ctx(), config, "miner-1")

    assert rows == [{"model": "RTX 4060 Ti", "memory_gb": 16}]
    assert _Client.instances[0]["base_url"] == "http://shop.test"
    assert _Client.instances[0]["headers"] == {"Authorization": "Bearer tok"}
    assert paths == ["/v1/gpu/"]


def test_shop_url_strips_version_suffix(monkeypatch):
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(dashboard_mod, "_shop_edge_auth_headers", lambda ctx: None)
    _spy_safe_get(monkeypatch, {"gpus": []})
    config = _config(shop_url="http://shop.test/v1")

    dashboard_mod._shop_gpus(_ctx(), config, "miner-1")

    assert _Client.instances[0]["base_url"] == "http://shop.test"


def test_edge_full_url_is_the_configured_shop_url(monkeypatch):
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(dashboard_mod, "_auth_headers", lambda ctx, role="client": None)
    paths = _spy_safe_get(monkeypatch, {"gpus": []})
    config = _config(edge_api_host="http://198.51.100.136", edge_api_port=8111)

    dashboard_mod._shop_gpus(_ctx(), config, "miner-1")

    assert _Client.instances[0]["base_url"] == "http://198.51.100.136"
    assert paths == ["/v1/gpu/"]


def test_bare_edge_host_keeps_configured_edge_port(monkeypatch):
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", _Client)
    monkeypatch.setattr(dashboard_mod, "_auth_headers", lambda ctx, role="client": None)
    _spy_safe_get(monkeypatch, {"gpus": []})
    config = _config(edge_api_host="shop.internal", edge_api_port=8111)

    dashboard_mod._shop_gpus(_ctx(), config, "miner-1")

    assert _Client.instances[0]["base_url"] == "http://shop.internal:8111"


def test_edge_api_host_fallback_is_a_trusted_credential_target(monkeypatch):
    """Live node0 shape: edge_api_host configured, shop_url absent — the real
    client constructor must accept the operator-configured host for the bearer."""
    _register_trusted_api_key_hosts(CLIConfig(edge_api_host="http://198.51.100.136"))
    monkeypatch.setattr(dashboard_mod, "_shop_edge_auth_headers", lambda ctx: {"Authorization": "Bearer tok"})
    paths = _spy_safe_get(monkeypatch, {"gpus": [{"model": "RTX 4060 Ti", "memory_gb": 15}]})
    config = _config(edge_api_host="http://198.51.100.136", edge_api_port=8111)

    rows = dashboard_mod._shop_gpus(_ctx(), config, "aitbc-miner-1")

    assert rows == [{"model": "RTX 4060 Ti", "memory_gb": 15}]
    assert paths == ["/v1/gpu/"]


def test_remote_gpu_service_url_wins_over_edge_fallback(monkeypatch):
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", _Client)

    def fake_safe_get(client: Any, path: str, params: dict | None = None, section: str | None = None):
        if path.startswith("/v1/miners/"):
            return []
        return {}

    monkeypatch.setattr(dashboard_mod, "_safe_get", fake_safe_get)
    config = _config(
        gpu_service_url="http://gpu-direct.test:8101",
        edge_api_host="http://shop.test",
    )

    dashboard_mod._shop_gpus(_ctx(), config, "miner-1")

    assert _Client.instances[0]["base_url"] == "http://gpu-direct.test:8101"


def test_connection_refused_section_is_marked_refused(monkeypatch):
    class _Down:
        def get_json(self, *args: Any, **kwargs: Any):
            raise dashboard_mod.NetworkError("GET request failed: [Errno 111] Connection refused")

    assert dashboard_mod._safe_get(cast(Any, _Down()), "/v1/gpu/", section="gpus") is None
    assert dashboard_mod._SECTION_FAILURES == {"gpus"}
    assert dashboard_mod._SECTION_REFUSED_FAILURES == {"gpus"}


def test_refused_section_exits_nonzero_even_when_other_sections_render():
    dashboard_mod._SECTION_FAILURES.add("gpus")
    dashboard_mod._SECTION_REFUSED_FAILURES.add("gpus")
    ctx = cast(Any, SimpleNamespace(obj={"output_format": "json"}))

    with pytest.raises(SystemExit) as exc:
        dashboard_mod._finish_dashboard(ctx, {"summary": {}}, "json", "T", "loaded", {"gpus", "wallets"})

    assert exc.value.code == 1


def test_non_refused_partial_failure_keeps_degraded_render():
    dashboard_mod._SECTION_FAILURES.add("gpus")
    ctx = cast(Any, SimpleNamespace(obj={"output_format": "json"}))

    dashboard_mod._finish_dashboard(ctx, {"summary": {}}, "json", "T", "loaded", {"gpus", "wallets"})


def test_shop_url_config_aliases(monkeypatch):
    monkeypatch.setenv("AITBC_SHOP_URL", "http://shop-env.test")
    assert CLIConfig().shop_url == "http://shop-env.test"
    assert CLIConfig(shop_url="http://shop-yaml.test").shop_url == "http://shop-yaml.test"


def test_shop_command_loopback_gpu_refusal_exits_nonzero(monkeypatch):
    """End-to-end row shape: a refused GPU section must fail the command even
    when the rest of the shop dashboard renders."""
    from click.testing import CliRunner

    config = _config(
        blockchain_rpc_url="http://rpc.test",
        coordinator_api_url="http://coord.test:8203",
        gpu_service_url="http://127.0.0.1:1",
        edge_api_host="localhost",
        hub_discovery_url=None,
        node_id="n1",
        wallet_daemon_url="http://wallet.test",
        wallet_api_key=None,
    )
    ctx_obj = {
        "config": config,
        "url": None,
        "api_key": None,
        "chain_id": "ait-devnet",
        "output_format": "json",
    }
    monkeypatch.setattr(dashboard_mod, "_coord_headers", lambda ctx: None)
    monkeypatch.setattr(dashboard_mod, "_shop_miner_activity", lambda *args: ([], {}))
    monkeypatch.setattr(dashboard_mod, "_shop_market_offers", lambda *args: [])
    monkeypatch.setattr(dashboard_mod, "_shop_sla_data", lambda miner_id: {"status": "ok"})
    monkeypatch.setattr(dashboard_mod, "_wallet_balance_rows", lambda *args: [])

    real_safe_get = dashboard_mod._safe_get
    gpu_hosts: list[str] = []

    def selective_safe_get(client: Any, path: str, params: dict | None = None, section: str | None = None):
        if path == "/v1/miners/m1/gpus" or path == "/v1/gpu/discover":
            gpu_hosts.append(str(getattr(client, "base_url", "")))
            return real_safe_get(client, path, params=params, section=section)
        if path == "/v1/monitoring/metrics":
            return {"jobs": {}, "miners": {}}
        return {}

    monkeypatch.setattr(dashboard_mod, "_safe_get", selective_safe_get)

    result = CliRunner().invoke(dashboard_mod.shop, ["--miner-id", "m1"], obj=ctx_obj)

    assert result.exit_code == 1
    assert gpu_hosts and "127.0.0.1:1" in gpu_hosts[0]
    assert "gpus" in result.output
    assert "connection-refused" in result.output
