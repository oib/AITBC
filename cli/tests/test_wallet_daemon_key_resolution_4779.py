"""#4779 pins — every wallet-daemon client must resolve the daemon key.

``aitbc wallet transactions`` and ``aitbc wallet bridge status --24h`` 401'd
on the hub: the client builders passed ``config.wallet_api_key`` raw, which
misses ``/etc/aitbc/aitbc-wallet.env`` — the file the wallet daemon itself
reads (#3932). Each builder now goes through ``_resolve_wallet_api_key``.

The ``--hub-url`` path is the exception by design: a remote hub's nginx edge
injects ``X-API-Key`` for the gated routes (#1204), so the client must stay
keyless — sending the *local* daemon key to a third-party origin is a
credential leak, not a fix.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import aitbc_cli.config as cli_config
from aitbc_cli.commands import wallet as wallet_mod
from aitbc_cli.commands.exchange import prepay as prepay_mod
import aitbc_cli.commands.market as market_mod
from aitbc_cli.commands.market import exchange as market_exchange_mod
from aitbc_cli.commands.wallet import bridge as bridge_mod
from aitbc_cli.utils import wallet_paths


def _config(**overrides: Any) -> SimpleNamespace:
    base = {
        "wallet_daemon_url": "http://127.0.0.1:8108/",
        "wallet_url": "http://127.0.0.1:8108",
        "wallet_api_key": "raw-config-key",
        "coordinator_api_key": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class _CapturingClient:
    """AITBCHTTPClient stand-in that records constructor kwargs."""

    captured: dict[str, Any] = {}
    response: Any = {"items": [], "wallets": []}

    def __init__(self, **kwargs: Any) -> None:
        type(self).captured = dict(kwargs)

    def get(self, path: str, **kwargs: Any) -> Any:
        return type(self).response


def _patch_client(monkeypatch, module, config_getter=None) -> None:
    monkeypatch.setattr(module, "AITBCHTTPClient", _CapturingClient)
    monkeypatch.setattr(module, "_resolve_wallet_api_key", lambda c: "resolved-daemon-key")
    if config_getter is not None:
        monkeypatch.setattr(module, "get_config", config_getter)


@pytest.fixture(autouse=True)
def _clean_captured():
    _CapturingClient.captured = {}
    _CapturingClient.response = {"items": [], "wallets": []}
    yield
    _CapturingClient.captured = {}


@pytest.mark.unit
def test_get_wallet_client_uses_the_daemon_key_resolver(monkeypatch) -> None:
    """``aitbc wallet transactions`` 401'd: raw config.wallet_api_key misses
    the daemon's own env file."""
    config = _config()
    _patch_client(monkeypatch, wallet_mod, lambda: config)
    wallet_mod.get_wallet_client()
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"
    assert _CapturingClient.captured["api_key"] != config.wallet_api_key


@pytest.mark.unit
def test_hub_bridge_client_local_uses_the_resolver(monkeypatch) -> None:
    """``aitbc wallet bridge status`` (local daemon) must resolve too."""
    config = _config()
    _patch_client(monkeypatch, bridge_mod, lambda: config)
    bridge_mod._hub_bridge_client(None)
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"
    assert _CapturingClient.captured["base_url"] == "http://127.0.0.1:8108"


@pytest.mark.unit
def test_hub_bridge_client_remote_hub_stays_keyless(monkeypatch) -> None:
    """``--hub-url`` targets a remote nginx edge that injects X-API-Key for
    the gated routes (#1204). The local daemon key must never be sent to a
    third-party origin — and config.wallet_api_key is exactly that key."""
    config = _config(wallet_api_key="local-daemon-secret")
    _patch_client(monkeypatch, bridge_mod, lambda: config)
    bridge_mod._hub_bridge_client("https://hub.example.com/some/path?x=1")
    assert _CapturingClient.captured["api_key"] is None
    assert _CapturingClient.captured["base_url"] == "https://hub.example.com"


@pytest.mark.unit
def test_prepaid_bridge_client_uses_the_resolver(monkeypatch) -> None:
    """``exchange prepay``'s /v1/bridge/status client is a daemon client."""
    monkeypatch.setattr(cli_config, "get_config", lambda: _config())
    monkeypatch.setattr(cli_config, "_resolve_wallet_api_key", lambda c: "resolved-daemon-key")
    monkeypatch.setattr(prepay_mod, "AITBCHTTPClient", _CapturingClient)
    prepay_mod._wallet_bridge_client(ctx=None)
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"


@pytest.mark.unit
def test_market_wallet_service_probe_uses_the_resolver(monkeypatch) -> None:
    """``market``'s localhost:8108 /v1/wallets probe is admin-gated."""
    _patch_client(monkeypatch, market_mod, lambda: _config())
    assert market_mod._wallet_service_wallets() == []
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"


@pytest.mark.unit
def test_market_exchange_client_uses_the_resolver(monkeypatch) -> None:
    """``market exchange``'s /v1/exchange/* client is a daemon client (#2548)."""
    _patch_client(monkeypatch, market_exchange_mod)
    market_exchange_mod._exchange_client(_config())
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"


@pytest.mark.unit
def test_daemon_keystore_probe_uses_the_resolver(monkeypatch) -> None:
    """``wallet_paths.daemon_keystore_has`` probes /v1/wallets on the daemon."""
    monkeypatch.setattr(cli_config, "get_config", lambda: _config())
    monkeypatch.setattr(cli_config, "_resolve_wallet_api_key", lambda c: "resolved-daemon-key")
    monkeypatch.setattr("aitbc_cli.utils.http_client.AITBCHTTPClient", _CapturingClient)
    assert wallet_paths.daemon_keystore_has("shop") is False
    assert _CapturingClient.captured["api_key"] == "resolved-daemon-key"
