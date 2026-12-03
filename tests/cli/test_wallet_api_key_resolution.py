"""Resolution-order pins for ``_resolve_wallet_api_key`` (#3932).

The wallet daemon's ``/v1/wallets`` routes are admin-gated on its own
``WALLET_API_KEY`` (falling back to the ``COORDINATOR_API_KEY`` in
``/etc/aitbc/aitbc-wallet.env`` outside the fail-closed gate, #1857).
That env file is not in ``_cli_env_files()``, and its coordinator key can
differ from the one the CLI resolves elsewhere — the shop dashboard's
wallets section 401'd on node2. The service's own env file must outrank
the generic config so a provisioned wallet key is never shadowed.
"""

import os
from types import SimpleNamespace

import pytest

from aitbc_cli.config import _resolve_wallet_api_key


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("WALLET_API_KEY", raising=False)
    os.environ.pop("AITBC_SKIP_ENV_FILES", None)


def _config(wallet_api_key=None, coordinator_api_key=None):
    return SimpleNamespace(wallet_api_key=wallet_api_key, coordinator_api_key=coordinator_api_key)


def _wallet_env(monkeypatch, mapping):
    def fake_parse(path):
        return dict(mapping) if "aitbc-wallet.env" in str(path) else {}

    monkeypatch.setattr("aitbc_cli.config._parse_env_file", fake_parse)


@pytest.mark.unit
def test_wallet_env_file_outranks_generic_config(monkeypatch):
    """The regression: config.wallet_api_key must not shadow the daemon's own key."""
    _wallet_env(monkeypatch, {"WALLET_API_KEY": "wallet-file-key"})
    assert _resolve_wallet_api_key(_config(wallet_api_key="generic")) == "wallet-file-key"


@pytest.mark.unit
def test_wallet_env_coordinator_key_is_daemon_fallback(monkeypatch):
    """No WALLET_API_KEY in the file: the daemon accepts its own COORDINATOR_API_KEY."""
    _wallet_env(monkeypatch, {"COORDINATOR_API_KEY": "wallet-env-coord"})
    assert _resolve_wallet_api_key(_config(coordinator_api_key="other-coord")) == "wallet-env-coord"


@pytest.mark.unit
def test_explicit_env_outranks_env_file(monkeypatch):
    monkeypatch.setenv("WALLET_API_KEY", "env-key")
    _wallet_env(monkeypatch, {"WALLET_API_KEY": "file-key"})
    assert _resolve_wallet_api_key(_config()) == "env-key"


@pytest.mark.unit
def test_config_wallet_api_key_is_last_resort(monkeypatch):
    _wallet_env(monkeypatch, {})
    assert _resolve_wallet_api_key(_config(wallet_api_key="config-key", coordinator_api_key="coord")) == "config-key"


@pytest.mark.unit
def test_config_coordinator_key_when_no_wallet_key(monkeypatch):
    _wallet_env(monkeypatch, {})
    assert _resolve_wallet_api_key(_config(coordinator_api_key="coord-key")) == "coord-key"


@pytest.mark.unit
def test_returns_none_when_nothing_configured(monkeypatch):
    _wallet_env(monkeypatch, {})
    assert _resolve_wallet_api_key(_config()) is None
