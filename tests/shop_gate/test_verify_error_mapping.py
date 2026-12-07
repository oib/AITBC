"""Pins for AUDIT-LIB-SHOP-GATE-VERIFIER-5XX-ANSWERS-401-AND-NON-ASCII-SECRET-ANSWERS-500-1 (#3091).

Two error-semantics bugs in ``require_job_access``/``_verify``:

1. A market-verifier 5xx (or any non-4xx non-200, transport failure,
   timeout, malformed 200 body) used to collapse into ``None`` and answer
   the buyer **401 "invalid access token"** — a verifier outage
   masquerading as an auth failure. It must answer **503**.
2. A non-ASCII ``X-Access-Secret`` raised ``UnicodeEncodeError`` inside
   httpx header encoding → **500**. It is a bad credential and must be a
   clean **401**.

Verifier 4xx (401/404 = rejected credential) keeps mapping to gate 401.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_KEY = "k0123456789abcdef"
_SECRET = "s3cr3t"
_JOB = "job-1"
_HEADERS = {"X-Access-Key": _KEY, "X-Access-Secret": _SECRET, "X-Job-Id": _JOB}


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/paid", dependencies=[Depends(shop_gate.require_job_access)])
    async def paid() -> dict[str, bool]:
        return {"ok": True}

    return app


def _request(headers: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(headers=headers)


class _Resp:
    def __init__(self, status_code: int, body: object = None, raw: str | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self._raw = raw
        self.text = raw or ""

    def json(self):
        if self._raw is not None:
            import json

            return json.loads(self._raw)
        return self._body


def _client(get: AsyncMock) -> SimpleNamespace:
    return SimpleNamespace(get=get)


# --- verifier non-200 mapping ----------------------------------------------


@pytest.mark.parametrize("code", [500, 502, 503])
@pytest.mark.asyncio
async def test_verify_verifier_5xx_is_503_not_401(code: int) -> None:
    get = AsyncMock(return_value=_Resp(code))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_verify_verifier_redirect_is_503_not_401() -> None:
    """A 3xx from the verifier is a misconfiguration, not a bad credential."""
    get = AsyncMock(return_value=_Resp(302))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_verify_transport_error_is_503() -> None:
    get = AsyncMock(side_effect=httpx.ConnectError("refused"))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_verify_timeout_is_503() -> None:
    get = AsyncMock(side_effect=httpx.TimeoutException("slow"))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


@pytest.mark.parametrize("code", [400, 401, 403, 404])
@pytest.mark.asyncio
async def test_verify_verifier_4xx_still_maps_to_401(code: int) -> None:
    """Credential rejections (market answers 401/404 for a bad token) keep
    the gate's 401 contract — unchanged by #3091."""
    get = AsyncMock(return_value=_Resp(code))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_verify_malformed_200_body_is_503_not_401() -> None:
    """A 200 that is not the verifier's job dict is a verifier contract
    violation — a fault, not a credential rejection."""
    get = AsyncMock(return_value=_Resp(200, raw="not-json"))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_verify_non_dict_200_body_is_503() -> None:
    get = AsyncMock(return_value=_Resp(200, body=["not", "a", "dict"]))
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(_HEADERS))
    assert ei.value.status_code == 503


# --- end-to-end through a FastAPI dependency -------------------------------


def test_paid_route_verifier_5xx_answers_503() -> None:
    get = AsyncMock(return_value=_Resp(500))
    client = TestClient(_app(), raise_server_exceptions=False)
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        resp = client.get("/paid", headers=_HEADERS)
    assert resp.status_code == 503


def test_paid_route_valid_token_still_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    # #4384: a passing token must also satisfy the service/provider binding.
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"whisper"}))
    monkeypatch.setattr(shop_gate, "_provider_signing_key", lambda _addr: "0xkey")
    get = AsyncMock(
        return_value=_Resp(
            200,
            body={"job_id": _JOB, "service_type": "whisper", "provider_address": "0x" + "11" * 20},
        )
    )
    client = TestClient(_app(), raise_server_exceptions=False)
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        resp = client.get("/paid", headers=_HEADERS)
    assert resp.status_code == 200


def test_paid_route_job_mismatch_still_403() -> None:
    get = AsyncMock(return_value=_Resp(200, body={"job_id": "other-job"}))
    client = TestClient(_app(), raise_server_exceptions=False)
    with (
        patch.object(shop_gate, "_verify_client", return_value=_client(get)),
        patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"),
    ):
        resp = client.get("/paid", headers=_HEADERS)
    assert resp.status_code == 403


# --- non-ASCII credential rejection ----------------------------------------


@pytest.mark.asyncio
async def test_non_ascii_secret_is_401_not_500() -> None:
    """The defect: httpx raised UnicodeEncodeError -> unhandled 500.
    The gate must reject it as a bad credential before any market call."""
    get = AsyncMock()
    headers = {**_HEADERS, "X-Access-Secret": "sëcret-🔑"}
    with patch.object(shop_gate, "_verify_client", return_value=_client(get)):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(headers))
    assert ei.value.status_code == 401
    get.assert_not_called()


@pytest.mark.asyncio
async def test_non_ascii_access_key_is_401() -> None:
    """X-Access-Key is regex-gated to ASCII already — pin that it stays 401."""
    get = AsyncMock()
    headers = {**_HEADERS, "X-Access-Key": "këy0123456789"}
    with patch.object(shop_gate, "_verify_client", return_value=_client(get)):
        with pytest.raises(HTTPException) as ei:
            await shop_gate.require_job_access(_request(headers))
    assert ei.value.status_code == 401
    get.assert_not_called()


@pytest.mark.asyncio
async def test_verify_non_ascii_secret_returns_none_not_raise() -> None:
    """Defense in depth: a direct _verify caller with a non-ASCII secret
    gets None (-> 401 at the gate), never an escaping UnicodeEncodeError."""
    # The real httpx client raises UnicodeEncodeError while encoding the
    # header — before any network I/O — so no mock transport is needed.
    with patch.object(shop_gate, "MARKET_VERIFY_URL", "http://market.test"):
        job = await shop_gate._verify(_KEY, "sëcret")
    assert job is None
