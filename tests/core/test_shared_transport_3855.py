"""Pin tests for #3855 (MEM-HTTP-CLIENT-CHURN-1).

Coordinator-api built a fresh ``AITBCHTTPClient`` /
``AsyncAITBCHTTPClient`` / wallet adapter per request; each carried its own
connection pool that was never closed, so sockets lingered until GC. The fix
shares the transport pools process-wide (shared ``requests`` adapters for the
sync client, ``SharedHttpClient`` for the async client and ``BridgeClient``,
a shared adapter cache in ``WalletAdapterFactory``) while keeping the
per-instance client state (circuit breaker, rate limiter, cache) untouched.

These tests fail on the pre-fix tree.
"""

import asyncio
import re

import pytest

from aitbc.network import AITBCHTTPClient, AsyncAITBCHTTPClient
from aitbc.network.http_pool import SharedHttpClient


def test_sync_clients_share_connection_pool() -> None:
    """Two sync clients with different configs still draw from one pool."""
    c1 = AITBCHTTPClient(timeout=1.0)
    c2 = AITBCHTTPClient(timeout=2.0, api_key="pin-key")
    assert c1.session.get_adapter("https://node.example.com") is c2.session.get_adapter("https://node.example.com")
    assert c1.session.get_adapter("http://node.example.com") is c2.session.get_adapter("http://node.example.com")


@pytest.mark.asyncio
async def test_async_client_routes_through_shared_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """AsyncAITBCHTTPClient must not open a fresh httpx.AsyncClient per call."""
    seen: dict = {}

    class _Resp:
        content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {}

    async def fake_get(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return _Resp()

    monkeypatch.setattr(SharedHttpClient, "get", staticmethod(fake_get))

    client = AsyncAITBCHTTPClient(base_url="http://127.0.0.1:1", timeout=7.0, max_retries=0)
    result = await client.get("/rpc/head")
    assert result == {}
    assert seen["url"] == "http://127.0.0.1:1/rpc/head"
    # Per-request timeout preserves the old client-level timeout semantics.
    assert seen["kwargs"]["timeout"] == 7.0


@pytest.mark.asyncio
async def test_async_client_reuses_pool_across_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated async calls go through the same SharedHttpClient singleton."""
    calls = []

    class _Resp:
        content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {}

    async def fake_get(url, **kwargs):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(SharedHttpClient, "get", staticmethod(fake_get))

    client = AsyncAITBCHTTPClient(base_url="http://127.0.0.1:1", timeout=1.0, max_retries=0)
    await client.get("/a")
    await client.get("/b")
    assert calls == ["http://127.0.0.1:1/a", "http://127.0.0.1:1/b"]


def test_transaction_statistics_query_is_bounded() -> None:
    """get_transaction_statistics must not run an unbounded .all() scan."""
    from coordinator_api.contexts.cross_chain.services.multi_chain_transaction_manager import (
        ChainTransactionManager,
    )

    class _Scalars:
        def all(self):
            return []

    class _Result:
        def scalars(self):
            return _Scalars()

    class _Session:
        def __init__(self) -> None:
            self.statements = []

        def execute(self, stmt, *args, **kwargs):
            self.statements.append(stmt)
            return _Result()

    session = _Session()
    manager = ChainTransactionManager(session)  # type: ignore[arg-type]
    asyncio.run(manager.get_transaction_statistics(24))
    assert session.statements, "expected the statistics query to execute"
    sql = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    # \b keeps gas_limit from matching; a real LIMIT clause is what we pin.
    assert re.search(r"\bLIMIT\b", sql, re.IGNORECASE), sql
