"""#4165 (AUDIT-MCPS-GET-GPU-INFO-SENDS-NO-GPU-API-KEY-1):

``aitbc http call --auth gpu`` resolves ``config.gpu_api_key`` and sends it
as ``X-API-Key``. The gpu service has required ``GPU_API_KEY`` on
``/v1/gpu/*`` since #2808, but no ``--auth`` kind carried that credential —
``get_gpu_info`` was refused on every call. ``gpu`` joins the service-key
kinds (``miner``/``rpc``): the configured key wins over the ``aitbc auth
login`` store, which must not shadow it (#2271 parity).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import click
import pytest

from aitbc_cli.auth import AuthManager
from aitbc_cli.commands import http as http_module


def _config(gpu_api_key: str | None = "gpu-key-123") -> SimpleNamespace:
    return SimpleNamespace(gpu_api_key=gpu_api_key)


class TestResolveAuthKey:
    def test_gpu_kind_resolves_config_key(self):
        with mock.patch.object(http_module, "get_config", return_value=_config()):
            assert http_module._resolve_auth_key(None, "gpu") == "gpu-key-123"

    def test_gpu_kind_none_key(self):
        with mock.patch.object(http_module, "get_config", return_value=_config(None)):
            assert http_module._resolve_auth_key(None, "gpu") is None

    def test_explicit_api_key_short_circuits(self):
        assert http_module._resolve_auth_key("explicit", "gpu") is None


@pytest.fixture
def stored_credential(monkeypatch):
    monkeypatch.setattr(
        AuthManager, "get_credential", lambda self, name, environment="default", quiet=False: "stored-client-cred"
    )


def _client(auth_kind: str, resolved_key: str | None, api_key: str | None = None):
    return http_module._auth_client(
        base_url="http://127.0.0.1:8101",
        timeout=10,
        url=None,
        api_key=api_key,
        resolved_key=resolved_key,
        auth_kind=auth_kind,
        path="v1/gpu/gpu-1",
    )


def test_gpu_client_sends_config_key_as_x_api_key(stored_credential):
    """The stored client credential must not shadow the GPU service key —
    the gated routes only accept X-API-Key."""
    client = _client("gpu", "gpu-key-123")
    assert client.headers.get("X-API-Key") == "gpu-key-123"
    assert "Authorization" not in client.headers
    client.close()


def test_gpu_explicit_api_key_wins(stored_credential):
    client = _client("gpu", "gpu-key-123", api_key="explicit-key")
    assert client.headers.get("X-API-Key") == "explicit-key"
    client.close()


def test_gpu_url_retarget_suppresses_config_key(stored_credential):
    """--url retargets must never carry the configured GPU key (#2217 rule)."""
    client = http_module._auth_client(
        base_url="http://evil.example",
        timeout=10,
        url="http://evil.example",
        api_key=None,
        resolved_key="gpu-key-123",
        auth_kind="gpu",
        path="v1/gpu/gpu-1",
    )
    assert client.headers.get("X-API-Key") != "gpu-key-123"
    client.close()


def test_auth_choice_accepts_gpu():
    """``--auth gpu`` is a valid spelling of the http call option."""
    option = next(p for p in http_module.call_http.params if p.name == "auth_kind")
    assert isinstance(option.type, click.Choice)
    assert "gpu" in option.type.choices
