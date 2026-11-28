"""Pins for AUDIT-LIB-CIRCUIT-BREAKER-HALF-OPEN-WEDGES-…-1 (#3102).

A half-open probe that ends in ``AmbiguousRequestError`` (POST 5xx or
post-send timeout without an Idempotency-Key) used to escape the
client's ``except RetryError``/``except RequestException`` clauses
unrecorded — ``AmbiguousRequestError`` is a ``NetworkError``, not a
``RetryError`` — so the breaker stayed half-open and rejected every
later call until restart. Every verb now records the outcome before
re-raising.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from aitbc.exceptions import AmbiguousRequestError, CircuitBreakerOpenError, NetworkError
from aitbc.network import AITBCHTTPClient, AsyncAITBCHTTPClient


def _sync_client() -> AITBCHTTPClient:
    return AITBCHTTPClient(
        base_url="http://node.test",
        circuit_breaker_threshold=1,
        timeout=5,
        max_retries=0,
    )


def _open_breaker(client: AITBCHTTPClient) -> None:
    """Trip the breaker with one transport failure, then age open_time
    past the recovery timeout so the next call becomes the probe."""
    with patch.object(client.session, "get", side_effect=requests.ConnectionError("down")):
        with pytest.raises(NetworkError):
            client.get("/health")
    assert client.circuit_breaker.is_open is True
    client.circuit_breaker.timeout = 0
    client.circuit_breaker.open_time = datetime.now(UTC) - timedelta(seconds=1)


def _resp_500() -> requests.HTTPError:
    resp = MagicMock()
    resp.status_code = 500
    resp.json.return_value = {"detail": "upstream exploded"}
    err = requests.HTTPError("500 Server Error for url: http://node.test/x")
    err.response = resp
    return err


def test_sync_ambiguous_probe_reopens_breaker() -> None:
    """The wedge shape: probe POST gets a 5xx with no idempotency key →
    AmbiguousRequestError must record a failure and reopen the breaker,
    not leave it half-open forever."""
    client = _sync_client()
    _open_breaker(client)

    with patch.object(client.session, "post", side_effect=_resp_500()):
        with pytest.raises(AmbiguousRequestError):
            client.post("/rpc/tx", json={})

    state = client.circuit_breaker.get_state()
    assert state["state"] == "open", f"probe outcome unrecorded: {state}"
    assert state["is_open"] is True

    # and the breaker actually blocks again until the next timeout
    client.circuit_breaker.timeout = 3600
    client.circuit_breaker.open_time = datetime.now(UTC)
    with pytest.raises(CircuitBreakerOpenError):
        client.get("/health")


@pytest.mark.asyncio
async def test_async_ambiguous_probe_reopens_breaker() -> None:
    client = AsyncAITBCHTTPClient(
        base_url="http://node.test",
        circuit_breaker_threshold=1,
        timeout=5,
        max_retries=0,
    )
    # open via a transport failure on GET
    import httpx

    with patch("httpx.AsyncClient.get", side_effect=httpx.ConnectError("down")):
        with pytest.raises(NetworkError):
            await client.get("/health")
    assert client.circuit_breaker.is_open is True
    client.circuit_breaker.timeout = 0
    client.circuit_breaker.open_time = datetime.now(UTC) - timedelta(seconds=1)

    req = httpx.Request("POST", "http://node.test/x")
    resp = httpx.Response(500, json={"detail": "upstream exploded"}, request=req)
    err = httpx.HTTPStatusError("500", request=req, response=resp)
    with patch("httpx.AsyncClient.post", side_effect=err):
        with pytest.raises(AmbiguousRequestError):
            await client.post("/rpc/tx", json={})

    state = client.circuit_breaker.get_state()
    assert state["state"] == "open", f"probe outcome unrecorded: {state}"
    assert state["is_open"] is True
    await client.close()
