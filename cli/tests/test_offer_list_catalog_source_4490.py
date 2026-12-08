"""PLAY-MKT-OFFERS-LISTING-EMPTY-1 (#4490): `aitbc market offer-list` must
read the singular catalog registry (/v1/market/offer), not the plural
GPU-marketplace table (/v1/market/offers).

Software offers are published to the chain listing plus the singular
catalog; nothing in the publish path ever writes the plural marketplace
table, so a listing sourced there is empty for software offers by
construction — the sandbox showed exactly that (marketplaceoffer 0 rows,
softwareservice 4 rows). The catalog rows carry provider_address /
service_type / status, the exact keys the provider filter uses.
"""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.market.offers as offers_mod
from aitbc_cli.commands.market import market

_WALLET = "0xabc"

_CATALOG_RESPONSE = {
    "offers": [
        {
            "offer_id": "sw_offer_1",
            "plugin_id": "whisper-base",
            "provider_address": _WALLET,
            "service_type": "whisper",
            "status": "active",
        },
        {
            "offer_id": "sw_offer_2",
            "plugin_id": "ffmpeg-h264",
            "provider_address": _WALLET,
            "service_type": "ffmpeg",
            "status": "active",
        },
        {
            "offer_id": "sw_offer_3",
            "plugin_id": "ipfs-host",
            "provider_address": "0xdef",
            "service_type": "ipfs",
            "status": "active",
        },
    ],
    "total": 3,
}


class _RecordingClient:
    """Records every queried path; answers the catalog shape."""

    def __init__(self):
        self.paths: list[str] = []

    def get_json(self, path, params=None):
        self.paths.append(path)
        return _CATALOG_RESPONSE

    def get(self, path, params=None):
        self.paths.append(path)
        return _CATALOG_RESPONSE

    def close(self):
        pass


@pytest.fixture
def runner():
    return CliRunner()


def _patch(monkeypatch, client):
    monkeypatch.setattr(offers_mod, "AITBCHTTPClient", lambda *a, **kw: client)
    monkeypatch.setattr(offers_mod, "get_market_wallet", lambda *a, **kw: (_WALLET, None, "test"))
    monkeypatch.setattr(
        offers_mod,
        "get_config",
        lambda *a, **kw: SimpleNamespace(hub_discovery_url="http://hub"),
    )


def test_offer_list_queries_singular_catalog(runner, monkeypatch):
    client = _RecordingClient()
    _patch(monkeypatch, client)
    result = runner.invoke(market, ["offer-list", "--output", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    assert client.paths, "no market query was issued"
    assert all(path == "/v1/market/offer" for path in client.paths), client.paths


def test_offer_list_renders_own_catalog_offers(runner, monkeypatch):
    client = _RecordingClient()
    _patch(monkeypatch, client)
    result = runner.invoke(market, ["offer-list", "--output", "json"], obj={"output_format": "json"})
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [row["offer_id"] for row in payload] == ["sw_offer_1", "sw_offer_2"]


def test_offer_list_service_type_filter(runner, monkeypatch):
    client = _RecordingClient()
    _patch(monkeypatch, client)
    result = runner.invoke(
        market, ["offer-list", "--service-type", "whisper", "--output", "json"], obj={"output_format": "json"}
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [row["offer_id"] for row in payload] == ["sw_offer_1"]
