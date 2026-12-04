"""CLI-MARKET-OFFER-HTTP-TO-HTTPS-REWRITE-1 (#3996).

Market-service registration must honor an explicit hub URL scheme. HTTPS is
only the normalization default for scheme-less hostnames; it must not be
rewritten over an operator-configured plain-HTTP private mesh edge.
"""

from types import SimpleNamespace

import pytest

import aitbc_cli.commands.market.offers as offers_mod


@pytest.fixture(autouse=True)
def _no_market_key(monkeypatch):
    monkeypatch.setattr(offers_mod, "get_config", lambda: SimpleNamespace(api_key=None))
    monkeypatch.setattr(offers_mod, "_resolve_market_api_key", lambda config: None)


@pytest.mark.unit
def test_explicit_http_hub_url_is_not_upgraded():
    client = offers_mod._market_service_client("http://10.103.5.113")

    assert client.base_url == "http://10.103.5.113"


@pytest.mark.unit
def test_explicit_http_hub_url_with_port_is_not_upgraded():
    client = offers_mod._market_service_client("http://hub.example.test:8080")

    assert client.base_url == "http://hub.example.test:8080"


@pytest.mark.unit
def test_explicit_https_hub_url_is_kept():
    client = offers_mod._market_service_client("https://hub.example.test")

    assert client.base_url == "https://hub.example.test"


@pytest.mark.unit
def test_bare_hostname_still_defaults_to_https():
    client = offers_mod._market_service_client("hub.example.test")

    assert client.base_url == "https://hub.example.test"
