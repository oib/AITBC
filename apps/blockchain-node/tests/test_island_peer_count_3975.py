"""#3975/#3978: follower islands count the upstream hub only while the lease lives.

Followers have no inbound lease subscribers and no gossip peers, so
``/rpc/islands`` reported peer_count=0 while the node was actively
following. v1 (#3975) counted any reachable hub; #3978 makes it
lease-truth: +1 only when the hub reports this node's lease valid —
a dead/expired/revoked lease on a reachable hub reads 0, because the
false green is exactly the incident class the metric exists for.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from aitbc_chain.rpc import islands as islands_module


def _island(*, is_hub: bool, peer_count: int = 0) -> Any:
    return SimpleNamespace(
        island_id="bc-2-island",
        island_name="default",
        chain_id="bc-2",
        chain_ids=["bc-2"],
        status=SimpleNamespace(value="active"),
        role="follower" if not is_hub else "hub",
        peer_count=peer_count,
        is_hub=is_hub,
        joined_at=1.0,
    )


class _Manager:
    def __init__(self, islands):
        self._islands = islands

    def get_all_islands(self):
        return list(self._islands)

    def get_island_info(self, island_id):
        return self._islands[0] if self._islands else None


@pytest.fixture(autouse=True)
def _reset_probe_cache():
    islands_module._upstream_probe_cache["at"] = 0.0
    islands_module._upstream_probe_cache["count"] = 0
    yield
    islands_module._upstream_probe_cache["at"] = 0.0
    islands_module._upstream_probe_cache["count"] = 0


def _wire(monkeypatch, island, *, lease_live: bool, hub_url: str | None = "https://hub.test/rpc"):
    monkeypatch.setattr(islands_module, "get_island_manager", lambda: _Manager([island]))

    async def _zero_subscribers():
        return 0

    monkeypatch.setattr(islands_module, "_subscriber_peer_count", _zero_subscribers)

    async def _probe(base: str, node_id: str) -> bool:
        return lease_live

    monkeypatch.setattr(islands_module, "_probe_upstream_lease", _probe)
    if hub_url is None:
        monkeypatch.delenv("HUB_RPC_URL", raising=False)
    else:
        monkeypatch.setenv("HUB_RPC_URL", hub_url)


@pytest.mark.asyncio
async def test_follower_counts_live_lease(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), lease_live=True)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 1


@pytest.mark.asyncio
async def test_follower_zero_when_lease_dead(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), lease_live=False)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 0


@pytest.mark.asyncio
async def test_follower_zero_without_hub_url(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), lease_live=True, hub_url=None)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 0


@pytest.mark.asyncio
async def test_hub_island_never_counts_upstream(monkeypatch):
    _wire(monkeypatch, _island(is_hub=True, peer_count=4), lease_live=True)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 4


@pytest.mark.asyncio
async def test_get_island_counts_upstream(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), lease_live=True)
    result = await islands_module.get_island("bc-2-island")
    assert result["peer_count"] == 1


@pytest.mark.asyncio
async def test_probe_result_cached(monkeypatch):
    calls: list[str] = []

    async def _probe(base: str, node_id: str) -> bool:
        calls.append(base)
        return True

    monkeypatch.setattr(islands_module, "_probe_upstream_lease", _probe)
    monkeypatch.setenv("HUB_RPC_URL", "https://hub.test/rpc")
    first = await islands_module._upstream_peer_count()
    second = await islands_module._upstream_peer_count()
    assert first == 1 and second == 1
    assert len(calls) == 1


# --- the probe itself: lease-truth semantics -----------------------------------


def _client_returning(status: int, body: dict | None = None):

    class _Resp:
        def __init__(self):
            self.status_code = status

        def json(self):
            return body or {}

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return _Resp()

    return _Client


@pytest.mark.asyncio
async def test_probe_valid_lease_counts(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _client_returning(200, {"valid": True, "remaining_seconds": 240}))
    assert await islands_module._probe_upstream_lease("https://hub.test/rpc", "node0") is True


@pytest.mark.asyncio
async def test_probe_expired_lease_counts_down(monkeypatch):
    """200 with valid=false — the row exists but the lease is dead."""
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _client_returning(200, {"valid": False, "remaining_seconds": 0}))
    assert await islands_module._probe_upstream_lease("https://hub.test/rpc", "node0") is False


@pytest.mark.asyncio
async def test_probe_lease_404_counts_down(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _client_returning(404))
    assert await islands_module._probe_upstream_lease("https://hub.test/rpc", "node0") is False


@pytest.mark.asyncio
async def test_probe_auth_refusal_counts_down(monkeypatch):
    """#3978 inversion of the v1 pin: a 401/403 no longer proves connectivity —
    without a valid lease read the metric cannot claim connected."""
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _client_returning(403))
    assert await islands_module._probe_upstream_lease("https://hub.test/rpc", "node0") is False


@pytest.mark.asyncio
async def test_probe_transport_error_counts_down(monkeypatch):
    import httpx

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    assert await islands_module._probe_upstream_lease("https://hub.test/rpc", "node0") is False


@pytest.mark.asyncio
async def test_local_node_id_matches_subscription_resolution(monkeypatch):
    """The lease probe must ask for the same node_id the node process
    registers with — NODE_ID env first, p2p_node_id fallback (main.py)."""
    monkeypatch.setenv("NODE_ID", "node0")
    assert islands_module._local_node_id() == "node0"
    monkeypatch.delenv("NODE_ID", raising=False)
    monkeypatch.setattr(islands_module.settings, "p2p_node_id", "node-abc123", raising=False)
    assert islands_module._local_node_id() == "node-abc123"
