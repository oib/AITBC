"""#3998: dashboard shop filters market offers by the provider wallet."""

from types import SimpleNamespace
from typing import Any, cast

import aitbc_cli.commands.dashboard as dashboard_mod

WALLET = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20


class _Client:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get_json(self, path, params=None, **kwargs):
        self.calls.append((path, dict(params or {})))
        return self.payload

    def close(self):
        pass


def test_shop_market_offers_use_miner_wallet_provider(monkeypatch):
    payload = {
        "offers": [
            {"plugin_id": "mine", "provider_address": WALLET, "node_id": "sha256-host"},
            {"plugin_id": "theirs", "provider_address": OTHER, "node_id": "sha256-other"},
        ]
    }
    client = _Client(payload)
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", lambda *a, **kw: client)
    monkeypatch.setattr(dashboard_mod, "_miner_env", lambda: {"SHOP_WALLET_ADDRESS": WALLET, "MINER_WALLET_ADDRESS": OTHER})
    monkeypatch.setattr(dashboard_mod, "_resolve_market_api_key", lambda config: None)
    config = SimpleNamespace(hub_discovery_url="http://market.test", node_id="node-1")
    ctx = cast(Any, SimpleNamespace(obj={}))

    rows = dashboard_mod._shop_market_offers(ctx, config, "aitbc-test-shop-miner", 10)

    assert client.calls[-1][1]["provider"] == dashboard_mod.to_canonical(WALLET)
    assert [r["Plugin ID"] for r in rows] == ["mine"]


def test_miner_wallet_is_provider_fallback(monkeypatch):
    payload = {"offers": [{"plugin_id": "mine", "provider_address": WALLET, "node_id": "sha256-host"}]}
    client = _Client(payload)
    monkeypatch.setattr(dashboard_mod, "AITBCHTTPClient", lambda *a, **kw: client)
    monkeypatch.setattr(dashboard_mod, "_miner_env", lambda: {"MINER_WALLET_ADDRESS": WALLET})
    monkeypatch.setattr(dashboard_mod, "_resolve_market_api_key", lambda config: None)
    config = SimpleNamespace(hub_discovery_url="http://market.test", node_id="node-1")
    ctx = cast(Any, SimpleNamespace(obj={}))

    rows = dashboard_mod._shop_market_offers(ctx, config, "aitbc-test-shop-miner", 10)

    assert client.calls[-1][1]["provider"] == dashboard_mod.to_canonical(WALLET)
    assert [r["Plugin ID"] for r in rows] == ["mine"]


def test_miner_env_reads_wallet_fields(monkeypatch, tmp_path):
    for key in (
        "MINER_ID",
        "MINER_API_KEY",
        "AITBC_API_KEY",
        "MINER_WALLET_ADDRESS",
        "SHOP_WALLET_ADDRESS",
    ):
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / "aitbc-miner.env"
    env_file.write_text(f"MINER_ID=miner-1\nMINER_API_KEY=mk\nMINER_WALLET_ADDRESS={WALLET}\n")
    monkeypatch.setattr(dashboard_mod, "_MINER_ENV_FILE", str(env_file))
    monkeypatch.setattr(dashboard_mod, "_MINER_UNIT_FILE", str(tmp_path / "missing.service"))

    values = dashboard_mod._miner_env()

    assert values["MINER_ID"] == "miner-1"
    assert values["MINER_API_KEY"] == "mk"
    assert values["MINER_WALLET_ADDRESS"] == WALLET
