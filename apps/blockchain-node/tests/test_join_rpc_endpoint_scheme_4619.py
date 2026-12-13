"""AUDIT: island join rpc_endpoint double-scheme (#4619).

``HUB_DISCOVERY_URL=http://10.103.5.113`` (scheme-ful, used on http-only
meshes) made ``_build_join_credentials`` emit
``https://http://10.103.5.113/rpc`` — every exchange-island call then dialed
``host='http'``. The advertised URL must carry exactly one scheme: a
scheme-ful operator value keeps its own scheme, a bare host keeps the
AITBC_PROTOCOL/default-https behaviour, and RPC_PUBLIC_ENDPOINT still wins
verbatim.
"""

from __future__ import annotations

import pytest

from aitbc_chain.rpc import islands as rpc_islands


@pytest.mark.parametrize(
    ("hub_host", "protocol", "expected"),
    [
        # bare host — unchanged legacy behaviour
        ("hub.example.net", None, "https://hub.example.net/rpc"),
        ("hub.example.net", "http", "http://hub.example.net/rpc"),
        # scheme-ful operator value — its own scheme wins, no double scheme
        ("http://10.103.5.113", None, "http://10.103.5.113/rpc"),
        ("https://hub.example.com", "http", "https://hub.example.com/rpc"),
        # port + path on the configured URL are preserved ahead of /rpc
        ("http://10.103.5.113:8202/base", None, "http://10.103.5.113:8202/base/rpc"),
    ],
)
def test_advertised_rpc_url_single_scheme(hub_host, protocol, expected, monkeypatch):
    if protocol is None:
        monkeypatch.delenv("AITBC_PROTOCOL", raising=False)
    else:
        monkeypatch.setenv("AITBC_PROTOCOL", protocol)
    assert rpc_islands._advertised_rpc_url(hub_host, "https" if protocol is None else protocol) == expected


def _credentials_with_host(monkeypatch, hub_host: str) -> dict:
    monkeypatch.setattr(rpc_islands, "_hub_advertised_host", lambda: hub_host)
    return rpc_islands._build_join_credentials("island-1", "Island One", "chain-x")


def test_join_credentials_scheme_ful_discovery_url(monkeypatch):
    monkeypatch.delenv("AITBC_PROTOCOL", raising=False)
    monkeypatch.delenv("RPC_PUBLIC_ENDPOINT", raising=False)
    creds = _credentials_with_host(monkeypatch, "http://10.103.5.113")
    assert creds["rpc_endpoint"] == "http://10.103.5.113/rpc"
    assert "://http" not in creds["rpc_endpoint"]


def test_join_credentials_bare_discovery_url_unchanged(monkeypatch):
    monkeypatch.delenv("AITBC_PROTOCOL", raising=False)
    monkeypatch.delenv("RPC_PUBLIC_ENDPOINT", raising=False)
    creds = _credentials_with_host(monkeypatch, "hub.example.net")
    assert creds["rpc_endpoint"] == "https://hub.example.net/rpc"


def test_join_credentials_public_endpoint_override_wins(monkeypatch):
    monkeypatch.setenv("RPC_PUBLIC_ENDPOINT", "https://public.example/rpc")
    creds = _credentials_with_host(monkeypatch, "http://10.103.5.113")
    assert creds["rpc_endpoint"] == "https://public.example/rpc"
