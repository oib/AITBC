"""Tests for aitbc.blockchain.rpc_client.BlockchainClient URL handling.

#2948: chain discovery registers public endpoints that already include the
``/rpc`` mount prefix (``https://hub.example/rpc``); the client appended
``/rpc/<endpoint>`` again and every registered chain reported unreachable.
"""

from __future__ import annotations

import httpx
import pytest

from aitbc.blockchain.rpc_client import BlockchainClient, _rpc_base_url


class TestRpcBaseUrl:
    def test_bare_host_unchanged(self):
        assert _rpc_base_url("http://127.0.0.1:8202") == "http://127.0.0.1:8202"

    def test_trailing_slash_stripped(self):
        assert _rpc_base_url("http://127.0.0.1:8202/") == "http://127.0.0.1:8202"

    def test_rpc_prefix_stripped(self):
        assert _rpc_base_url("https://hub.example.net/rpc") == "https://hub.example.net"

    def test_rpc_prefix_with_trailing_slash(self):
        assert _rpc_base_url("https://hub.example.net/rpc/") == "https://hub.example.net"

    def test_nested_rpc_prefix(self):
        assert _rpc_base_url("https://hub.example/api/rpc") == "https://hub.example/api"

    def test_hostname_rpc_not_treated_as_prefix(self):
        # 'http://rpc' has an empty path — '/rpc' must be a path segment,
        # not part of the authority.
        assert _rpc_base_url("http://rpc") == "http://rpc"

    def test_non_rpc_suffix_unchanged(self):
        assert _rpc_base_url("http://host:8202/rpcfoo") == "http://host:8202/rpcfoo"
        assert _rpc_base_url("http://host:8202/v1") == "http://host:8202/v1"


class TestClientUrlNormalization:
    def test_rpc_url_property_normalized(self):
        client = BlockchainClient(rpc_url="https://hub.example/rpc")
        assert client.rpc_url == "https://hub.example"

    async def test_get_chain_health_builds_single_rpc_prefix(self, monkeypatch) -> None:
        """The reported defect: /rpc/rpc/info must never be requested."""
        requested: list[str] = []

        class _Resp:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

            def json(self):
                return {"healthy": True}

        async def _fake_get(self, url, params=None):
            requested.append(str(url))
            return _Resp()

        monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
        client = BlockchainClient(rpc_url="https://hub.example/rpc")
        result = await client.get_chain_health("bc-2")
        await client.aclose()

        assert result == {"healthy": True}
        assert requested == ["https://hub.example/rpc/info"]


class _AccountResp:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)  # type: ignore[arg-type]

    def json(self):
        return self._payload


def _patch_account(monkeypatch, resp):
    async def _fake_get(self, url, params=None):
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)


class TestGetNonceFailClosed:
    """#3092: _get_nonce must never fabricate 0 on probe failure."""

    async def test_nonce_returned(self, monkeypatch) -> None:
        _patch_account(monkeypatch, _AccountResp(200, {"nonce": 7, "balance": 100}))
        client = BlockchainClient(rpc_url="http://node:8202")
        assert await client._get_nonce("0xabc") == 7
        await client.aclose()

    async def test_404_means_new_account_nonce_zero(self, monkeypatch) -> None:
        _patch_account(monkeypatch, _AccountResp(404))
        client = BlockchainClient(rpc_url="http://node:8202")
        assert await client._get_nonce("0xnew") == 0
        await client.aclose()

    async def test_http_error_raises_not_zero(self, monkeypatch) -> None:
        _patch_account(monkeypatch, _AccountResp(500))
        client = BlockchainClient(rpc_url="http://node:8202")
        with pytest.raises(httpx.HTTPStatusError):
            await client._get_nonce("0xabc")
        await client.aclose()

    async def test_transport_error_raises_not_zero(self, monkeypatch) -> None:
        async def _fake_get(self, url, params=None):
            raise httpx.ConnectError("refused")

        monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
        client = BlockchainClient(rpc_url="http://node:8202")
        with pytest.raises(httpx.ConnectError):
            await client._get_nonce("0xabc")
        await client.aclose()

    async def test_missing_nonce_key_raises(self, monkeypatch) -> None:
        _patch_account(monkeypatch, _AccountResp(200, {"balance": 5}))
        client = BlockchainClient(rpc_url="http://node:8202")
        with pytest.raises(KeyError):
            await client._get_nonce("0xabc")
        await client.aclose()

    async def test_malformed_nonce_raises(self, monkeypatch) -> None:
        for bad in ("7", 7.5, True, -1, None):
            _patch_account(monkeypatch, _AccountResp(200, {"nonce": bad}))
            client = BlockchainClient(rpc_url="http://node:8202")
            with pytest.raises((ValueError, KeyError)):
                await client._get_nonce("0xabc")
            await client.aclose()
