"""Pins for CHAIN-DB-BACKUP-ENDPOINT-MISSING-1 (#4126) — client side.

``NodeClient.backup_chain``/``restore_chain`` used to POST to
``/api/chains/...`` unconditionally — a surface that does not exist on the
chain rpc, so every call 404'd. They now pick the path by endpoint shape:
``/api/*`` endpoints keep the admin path, plain chain-rpc endpoints get
``/rpc/chains/...`` (the routes added in #4126).
"""

import httpx
import pytest

from aitbc_cli.core.config import NodeConfig
from aitbc_cli.core.node_client import NodeClient


def _cfg(endpoint: str) -> NodeConfig:
    return NodeConfig(id="n0", endpoint=endpoint)


@pytest.fixture
def fake_client(monkeypatch):
    calls: list[tuple[str, str, dict]] = []
    orig = httpx.AsyncClient

    def _mk(*args, **kwargs):
        def _h(req: httpx.Request) -> httpx.Response:
            import json as _json

            calls.append((req.method, req.url.path, _json.loads(req.content or b"{}")))
            return httpx.Response(200, json={"chain_id": "cb-x", "ok": True})

        return orig(transport=httpx.MockTransport(_h))

    monkeypatch.setattr(httpx, "AsyncClient", _mk)
    return calls


@pytest.mark.asyncio
async def test_backup_uses_rpc_route_on_chain_endpoint(fake_client):
    nc = NodeClient(_cfg("http://127.0.0.1:8202"))
    async with nc:
        await nc.backup_chain("cb-x", "/var/backups", compress=True, verify=True)
    method, path, payload = fake_client[-1]
    assert (method, path) == ("POST", "/rpc/chains/cb-x/backup")
    assert payload == {"backup_path": "/var/backups", "compress": True, "verify": True}


@pytest.mark.asyncio
async def test_backup_endpoint_with_rpc_suffix_not_doubled(fake_client):
    nc = NodeClient(_cfg("http://node.test:8202/rpc"))
    async with nc:
        await nc.backup_chain("cb-x", "/var/backups")
    assert fake_client[-1][1] == "/rpc/chains/cb-x/backup"


@pytest.mark.asyncio
async def test_backup_keeps_api_path_on_api_endpoint(fake_client):
    """Api-surface endpoints keep the legacy /api/chains path verbatim —
    the client does not reroute them to /rpc (#4126)."""
    nc = NodeClient(_cfg("http://node.test/api"))
    nc._dev_mocks_enabled = True
    async with nc:
        await nc.backup_chain("cb-x", "/var/backups")
    method, path, _ = fake_client[-1]
    assert method == "POST"
    assert path.endswith("/api/chains/cb-x/backup")
    assert "/rpc/" not in path


@pytest.mark.asyncio
async def test_restore_uses_rpc_route_on_chain_endpoint(fake_client):
    nc = NodeClient(_cfg("http://127.0.0.1:8202"))
    async with nc:
        await nc.restore_chain("/backups/cb-x_20261205T000000Z.db.gz", verify=True)
    method, path, payload = fake_client[-1]
    assert (method, path) == ("POST", "/rpc/chains/restore")
    assert payload["backup_file"] == "/backups/cb-x_20261205T000000Z.db.gz"
    assert payload["verify"] is True


@pytest.mark.asyncio
async def test_restore_keeps_api_path_on_api_endpoint(fake_client):
    nc = NodeClient(_cfg("http://node.test/api"))
    nc._dev_mocks_enabled = True
    async with nc:
        await nc.restore_chain("/backups/x.db")
    path = fake_client[-1][1]
    assert path.endswith("/api/chains/restore")
    assert "/rpc/" not in path
