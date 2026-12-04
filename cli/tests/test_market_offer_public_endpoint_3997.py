"""CLI-MARKET-OFFER-PUBLIC-ENDPOINT-DERIVATION-1 (#3997).

Software offers must honor an explicit ``shop_url`` base instead of deriving a
buyer endpoint from ``hub_discovery_url``. Private meshes configured with an IP
hub URL must not get ``https://node.http://<ip>/<service>`` endpoints.
"""

from types import SimpleNamespace

import aitbc_cli.commands.market.offers as offers_mod


def _config(**overrides):
    values = {"hub_discovery_url": "https://hub.example.com", "shop_url": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_shop_url_overrides_public_endpoint():
    public, local = offers_mod._offer_endpoints(
        _config(hub_discovery_url="http://10.103.5.113", shop_url="http://shop.test.aitbc.local"),
        "ollama",
        0,
        "",
    )
    assert public == "http://shop.test.aitbc.local/ollama"
    assert local == "http://localhost:11434"


def test_shop_url_strips_edge_v1_suffix_and_trailing_slash():
    public, _ = offers_mod._offer_endpoints(
        _config(shop_url="http://shop.test.aitbc.local:8111/v1/"),
        "whisper",
        0,
        "",
    )
    assert public == "http://shop.test.aitbc.local:8111/whisper"


def test_bare_shop_url_defaults_to_https():
    public, _ = offers_mod._offer_endpoints(
        _config(shop_url="shop.test.aitbc.local"),
        "ollama",
        0,
        "",
    )
    assert public == "https://shop.test.aitbc.local/ollama"


def test_ipfs_multiaddr_still_wins_over_shop_url():
    public, _ = offers_mod._offer_endpoints(
        _config(shop_url="http://shop.test.aitbc.local"),
        "ipfs",
        4001,
        "/ip4/10.0.0.2/tcp/4001",
    )
    assert public == "/ip4/10.0.0.2/tcp/4001"


def test_ip_hub_fallback_does_not_embed_url(monkeypatch):
    monkeypatch.setattr(offers_mod.socket, "getfqdn", lambda: "aitbc-test-shop")
    monkeypatch.setattr(offers_mod.socket, "gethostname", lambda: "aitbc-test-shop")
    public, _ = offers_mod._offer_endpoints(
        _config(hub_discovery_url="http://10.103.5.113"),
        "ollama",
        0,
        "",
    )
    assert public == "https://aitbc-test-shop/ollama"


def test_dns_hub_fallback_still_builds_node_hostname(monkeypatch):
    monkeypatch.setattr(offers_mod.socket, "getfqdn", lambda: "shop-1")
    monkeypatch.setattr(offers_mod.socket, "gethostname", lambda: "shop-1")
    public, _ = offers_mod._offer_endpoints(
        _config(hub_discovery_url="https://hub.example.com"),
        "ollama",
        0,
        "",
    )
    assert public == "https://shop-1.example.com/ollama"


def test_loopback_shop_url_is_not_public(monkeypatch):
    monkeypatch.setattr(offers_mod.socket, "getfqdn", lambda: "shop-1")
    monkeypatch.setattr(offers_mod.socket, "gethostname", lambda: "shop-1")
    public, _ = offers_mod._offer_endpoints(
        _config(shop_url="http://127.0.0.1:8111"),
        "ollama",
        0,
        "",
    )
    assert public == "https://shop-1.example.com/ollama"


def test_ipfs_public_multiaddr_prefers_public_v4():
    addrs = [
        "/ip4/10.0.0.2/tcp/4001",
        "/ip4/203.0.113.9/tcp/4001",
        "/ip6/fd00::1/tcp/4001",
    ]
    assert offers_mod._ipfs_public_multiaddr(addrs) == "/ip4/203.0.113.9/tcp/4001"


def test_ipfs_public_multiaddr_private_v4_beats_v6_ula():
    """All-private swarm: private /ip4/ must win over an IPv6 ULA (#4025)."""
    addrs = [
        "/ip4/10.103.5.150/tcp/4001/p2p/12D3KooWDRMM",
        "/ip4/127.0.0.1/tcp/4001",
        "/ip6/::1/tcp/4001",
        "/ip6/fd42:5173:63b1:a266:1266:6aff:fe53:42e9/tcp/4001/p2p/12D3KooWDRMM",
    ]
    assert offers_mod._ipfs_public_multiaddr(addrs) == "/ip4/10.103.5.150/tcp/4001/p2p/12D3KooWDRMM"


def test_ipfs_public_multiaddr_v6_only_falls_back_to_v6():
    addrs = ["/ip4/127.0.0.1/tcp/4001", "/ip6/fd00::5/tcp/4001"]
    assert offers_mod._ipfs_public_multiaddr(addrs) == "/ip6/fd00::5/tcp/4001"


def test_ipfs_public_multiaddr_loopback_v6_excluded():
    addrs = ["/ip6/::1/tcp/4001", "/ip6/fd00::5/tcp/4001"]
    assert offers_mod._ipfs_public_multiaddr(addrs) == "/ip6/fd00::5/tcp/4001"


def test_ipfs_public_multiaddr_empty_and_unmatched():
    assert offers_mod._ipfs_public_multiaddr([]) == ""
    assert offers_mod._ipfs_public_multiaddr(["/dns4/example.com/tcp/4001"]) == "/dns4/example.com/tcp/4001"


def test_invalid_shop_url_falls_back(monkeypatch, caplog):
    monkeypatch.setattr(offers_mod.socket, "getfqdn", lambda: "shop-1")
    monkeypatch.setattr(offers_mod.socket, "gethostname", lambda: "shop-1")
    public, _ = offers_mod._offer_endpoints(
        _config(shop_url="ftp://invalid.example"),
        "ollama",
        0,
        "",
    )
    assert public == "https://shop-1.example.com/ollama"
    assert "Ignoring invalid shop_url" in caplog.text
