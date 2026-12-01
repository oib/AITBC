"""#3709 pins: explorer transaction fallbacks must hit the real chain RPC
route ``GET /rpc/transaction/{tx_hash}`` — ``/rpc/tx/<hash>`` never
existed — and a fallback failure must surface as 503, not a 200 empty body.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

import chain_client
import routers.transactions as tx_router

REPO_ROOT = Path(__file__).resolve().parents[3]
CHAIN_RPC_ROUTES = REPO_ROOT / "apps" / "blockchain-node" / "src" / "aitbc_chain" / "rpc" / "routers" / "core.py"

CANONICAL = "0x" + "ab" * 32
BARE = "ab" * 32


class _FakeClient:
    """Captures the request URL; returns a canned response or raises."""

    seen: list[str] = []
    mode: str = "ok"

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, **kw):
        type(self).seen.append(url)
        if type(self).mode == "boom":
            raise httpx.ConnectError("rpc down")
        return type(self).response


class _Resp:
    status_code = 200

    def json(self):
        return {"tx_hash": CANONICAL, "status": "confirmed"}


def _patch_dbless(monkeypatch):
    monkeypatch.setattr(chain_client, "chain_db_path", lambda: None)
    monkeypatch.setattr(tx_router, "chain_db_path_for", lambda cid: None)
    _FakeClient.seen = []
    _FakeClient.mode = "ok"
    _FakeClient.response = _Resp()
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)


def test_chain_client_fallback_uses_real_route(monkeypatch):
    _patch_dbless(monkeypatch)
    out = asyncio.run(chain_client.get_transaction(CANONICAL))
    assert out["tx_hash"] == CANONICAL
    assert _FakeClient.seen == [f"{chain_client.BLOCKCHAIN_RPC_URL}/rpc/transaction/{CANONICAL}"]


def test_by_hash_fallback_uses_real_route(monkeypatch):
    _patch_dbless(monkeypatch)
    out = asyncio.run(tx_router.api_transaction_by_hash(BARE))
    assert out["tx_hash"] == CANONICAL
    assert _FakeClient.seen == [f"{chain_client.BLOCKCHAIN_RPC_URL}/rpc/transaction/{CANONICAL}"]


def test_by_hash_fallback_error_is_503_not_empty_200(monkeypatch):
    _patch_dbless(monkeypatch)
    _FakeClient.mode = "boom"
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(tx_router.api_transaction_by_hash(CANONICAL))
    assert excinfo.value.status_code == 503


def test_fallback_route_exists_in_chain_rpc_table():
    """The path the explorer falls back to must be a route the chain RPC
    actually registers — pin the two sides together."""
    text = CHAIN_RPC_ROUTES.read_text()
    assert '@router.get("/transaction/{tx_hash}"' in text
