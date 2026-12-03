"""#3975: follower islands count the reachable upstream hub as a peer.

Followers have no inbound lease subscribers and no gossip peers, so
``/rpc/islands`` reported peer_count=0 while the node was actively
following. The follower's island link is its outbound hub subscription —
hub reachability now counts as one peer on non-hub islands.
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


def _wire(monkeypatch, island, *, hub_reachable: bool, hub_url: str | None = "https://hub.test/rpc"):
    monkeypatch.setattr(islands_module, "get_island_manager", lambda: _Manager([island]))

    async def _zero_subscribers():
        return 0

    monkeypatch.setattr(islands_module, "_subscriber_peer_count", _zero_subscribers)

    async def _probe(base: str) -> bool:
        return hub_reachable

    monkeypatch.setattr(islands_module, "_probe_hub_reachable", _probe)
    if hub_url is None:
        monkeypatch.delenv("HUB_RPC_URL", raising=False)
    else:
        monkeypatch.setenv("HUB_RPC_URL", hub_url)


@pytest.mark.asyncio
async def test_follower_counts_reachable_hub(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), hub_reachable=True)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 1


@pytest.mark.asyncio
async def test_follower_zero_when_hub_unreachable(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), hub_reachable=False)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 0


@pytest.mark.asyncio
async def test_follower_zero_without_hub_url(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), hub_reachable=True, hub_url=None)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 0


@pytest.mark.asyncio
async def test_hub_island_never_counts_upstream(monkeypatch):
    _wire(monkeypatch, _island(is_hub=True, peer_count=4), hub_reachable=True)
    result = await islands_module.list_islands()
    assert result["islands"][0]["peer_count"] == 4


@pytest.mark.asyncio
async def test_get_island_counts_upstream(monkeypatch):
    _wire(monkeypatch, _island(is_hub=False), hub_reachable=True)
    result = await islands_module.get_island("bc-2-island")
    assert result["peer_count"] == 1


@pytest.mark.asyncio
async def test_probe_result_cached(monkeypatch):
    calls: list[str] = []

    async def _probe(base: str) -> bool:
        calls.append(base)
        return True

    monkeypatch.setattr(islands_module, "_probe_hub_reachable", _probe)
    monkeypatch.setenv("HUB_RPC_URL", "https://hub.test/rpc")
    first = await islands_module._upstream_peer_count()
    second = await islands_module._upstream_peer_count()
    assert first == 1 and second == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_probe_any_http_status_counts(monkeypatch):
    """A 401/403 response still proves reachability — only transport fails count as down."""
    import httpx

    class _Resp:
        status_code = 403

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    assert await islands_module._probe_hub_reachable("https://hub.test/rpc") is True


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

        async def get(self, url):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    assert await islands_module._probe_hub_reachable("https://hub.test/rpc") is False
