"""Pins for #3318 — bridge routes must map client errors to 4xx and
upstream failures to 502/504, never 500/503-for-client-error or leaked
internals.

Covers: NaN/Infinity/huge body amounts (4 routes), CAS loss -> 409 on
deposit verify/complete, /withdraw/build upstream status mapping +
internal-URL leak, /withdraw/submit upstream mapping + empty-hash lie,
and /exchange/price.json 200-on-failure.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from eth_utils import to_checksum_address
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import wallet_app.bridge.bridge_routes as br
from wallet_app.bridge.bridge_db import init_db, insert_deposit


@pytest.fixture(autouse=True)
def _withdraw_lane_on(monkeypatch):
    """#5010: the withdraw routes refuse while the lane is off — this file
    exercises the lane-on error mappings, so the lane is explicitly on."""
    monkeypatch.setenv("BRIDGE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_WITHDRAW_ENABLED", "true")


@pytest.fixture
def bridge_db(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield str(db_path)


@pytest.fixture
def client(bridge_db):
    app = FastAPI()
    app.include_router(br.router)
    # Unfixed code raises InvalidOperation/etc. inside handlers — surface the
    # real 500 instead of letting TestClient re-raise into the test.
    return TestClient(app, raise_server_exceptions=False)


def _addr(ch: str) -> str:
    return to_checksum_address("0x" + ch * 40)


class TestBodyAmountValidation:
    """NaN/sNaN/Infinity/huge-exponent amounts must 400, not 500."""

    @pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
    def test_deposit_rejects_non_finite_amount(self, client, bad):
        resp = client.post("/v1/bridge/deposit", json={"eth_amount": bad, "ait_address": _addr("a")})
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad", ["NaN", "Infinity"])
    def test_withdraw_estimate_rejects_non_finite_amount(self, client, bad):
        resp = client.post("/v1/bridge/withdraw/estimate", json={"ait_amount": bad, "eth_address": _addr("b")})
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad", ["NaN", "sNaN", "1e30"])
    def test_withdraw_build_rejects_bad_amount(self, client, bad):
        resp = client.post(
            "/v1/bridge/withdraw/build",
            json={"ait_amount": bad, "eth_address": _addr("c"), "from_address": _addr("d")},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad", ["NaN", "Infinity", "1e30"])
    def test_sell_quote_params_reject_bad_amount(self, bad):
        with pytest.raises(HTTPException) as exc:
            br._validate_sell_quote_params({"ait_amount": bad, "eth_address": _addr("e"), "ait_address": _addr("f")})
        assert exc.value.status_code == 400

    def test_deposit_rejects_unreasonably_large_finite_amount(self, client, monkeypatch):
        """1e30 is finite and positive but crashes Decimal quantize() later —
        it must die at the door."""

        async def _ait(_eth):
            return Decimal("1")

        async def _rates():
            return {"success": True, "eth_usd": Decimal("3000"), "ait_usd": Decimal("0.27"), "timestamp": "t"}

        monkeypatch.setattr(br, "calculate_ait_amount", _ait)
        monkeypatch.setattr(br, "get_exchange_rate", _rates)
        monkeypatch.setenv("ETH_WALLET_ADDRESS", _addr("1"))

        resp = client.post("/v1/bridge/deposit", json={"eth_amount": "1e30", "ait_address": _addr("a")})
        assert resp.status_code == 400


class TestDepositCasLoss:
    """A lost status CAS is a conflict (409), not a server error (500)."""

    def _deposit(self, status: str) -> str:
        return insert_deposit(
            tx_hash="0x" + "ab" * 32,
            from_address=_addr("9"),
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            status=status,
        )

    def test_verify_cas_loss_is_409(self, bridge_db, monkeypatch):
        deposit_id = self._deposit("pending")
        monkeypatch.setattr(br, "update_deposit_status", lambda *a, **k: False)

        with pytest.raises(HTTPException) as exc:
            br.verify_deposit(deposit_id, None)
        assert exc.value.status_code == 409

    def test_complete_cas_loss_is_409(self, bridge_db, monkeypatch):
        deposit_id = self._deposit("verified")
        monkeypatch.setattr(br, "update_deposit_status", lambda *a, **k: False)

        with pytest.raises(HTTPException) as exc:
            br.complete_deposit(deposit_id, None)
        assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# /withdraw/build + /withdraw/submit upstream mapping
# ---------------------------------------------------------------------------


def _build_body() -> dict:
    return {"ait_amount": "1", "eth_address": _addr("c"), "from_address": _addr("d")}


def _stub_build_deps(monkeypatch, get_impl):
    monkeypatch.setattr(br, "SharedHttpClient", type("C", (), {"get": staticmethod(get_impl)}))
    monkeypatch.setattr(br, "resolve_chain_id", lambda: "test-chain")
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://internal-rpc:8202")

    async def _estimate(_ait):
        return {"fee_ait": Decimal("0.01"), "net_ait": Decimal("0.99"), "amount_eth": Decimal("0.001")}

    monkeypatch.setattr(br, "calculate_eth_amount", _estimate)


async def _build_status(monkeypatch, get_impl) -> int:
    _stub_build_deps(monkeypatch, get_impl)
    try:
        await br.bridge_withdraw_build(_build_body())
    except HTTPException as exc:
        return exc.status_code
    return 200


class TestWithdrawBuildUpstream:
    @pytest.mark.asyncio
    async def test_unknown_from_address_is_404_not_503_traceback(self, monkeypatch):
        async def _get(url, **kw):
            raise httpx.HTTPStatusError(
                "404",
                request=httpx.Request("GET", url),
                response=httpx.Response(404, json={"error": "unknown account"}),
            )

        assert await _build_status(monkeypatch, _get) == 404

    @pytest.mark.asyncio
    async def test_upstream_5xx_is_502(self, monkeypatch):
        async def _get(url, **kw):
            raise httpx.HTTPStatusError(
                "503",
                request=httpx.Request("GET", url),
                response=httpx.Response(503, json={"error": "node down"}),
            )

        assert await _build_status(monkeypatch, _get) == 502

    @pytest.mark.asyncio
    async def test_upstream_timeout_is_504(self, monkeypatch):
        async def _get(url, **kw):
            raise httpx.TimeoutException("slow", request=httpx.Request("GET", url))

        assert await _build_status(monkeypatch, _get) == 504

    @pytest.mark.asyncio
    async def test_submit_to_does_not_leak_internal_url(self, monkeypatch):
        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"nonce": 7}

        async def _get(url, **kw):
            return _Resp()

        _stub_build_deps(monkeypatch, _get)
        result = await br.bridge_withdraw_build(_build_body())
        submit_to = result["instructions"]["submit_to"]
        assert "http" not in submit_to and "8202" not in submit_to
        assert submit_to == "/v1/bridge/withdraw/submit"


class _FakeAsyncClient:
    """httpx.AsyncClient stand-in for /withdraw/submit pins."""

    behavior: object = None

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, **kw):
        behavior = _FakeAsyncClient.behavior
        if isinstance(behavior, Exception):
            raise behavior
        return behavior


@pytest.fixture
def submit_client(bridge_db, monkeypatch):
    app = FastAPI()
    app.include_router(br.router)
    return TestClient(app, raise_server_exceptions=False)


def _submit(client, monkeypatch, behavior):
    _FakeAsyncClient.behavior = behavior
    monkeypatch.setattr(br.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setenv("BLOCKCHAIN_RPC_URL", "http://internal-rpc:8202")
    return client.post("/v1/bridge/withdraw/submit", json={"signed_tx": {"type": "BRIDGE_WITHDRAW"}})


class _JsonResp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "http://internal-rpc:8202/rpc/transaction"),
                response=httpx.Response(self.status_code, json=self._data),
            )

    def json(self):
        return self._data


class TestWithdrawSubmitUpstream:
    def test_upstream_5xx_is_502_not_400_with_url(self, submit_client, monkeypatch):
        resp = _submit(submit_client, monkeypatch, _JsonResp({"error": "boom"}, status_code=503))
        assert resp.status_code == 502
        assert "internal-rpc" not in resp.text and "8202" not in resp.text

    def test_upstream_timeout_is_504(self, submit_client, monkeypatch):
        resp = _submit(
            submit_client,
            monkeypatch,
            httpx.TimeoutException("slow", request=httpx.Request("POST", "http://x")),
        )
        assert resp.status_code == 504

    def test_missing_tx_hash_is_502_not_submitted(self, submit_client, monkeypatch):
        resp = _submit(submit_client, monkeypatch, _JsonResp({"ok": True}))
        assert resp.status_code == 502

    def test_real_hash_still_submits(self, submit_client, monkeypatch):
        resp = _submit(submit_client, monkeypatch, _JsonResp({"transaction_hash": "0x" + "cd" * 32}))
        assert resp.status_code == 200
        assert resp.json()["ait_tx_hash"] == "0x" + "cd" * 32


class TestPriceJsonFailure:
    def test_price_json_failure_is_503_not_200_error_body(self, client, monkeypatch):
        async def _fail():
            return {"success": False, "error": "no prices"}

        # exchange_price_json resolves get_exchange_rate from bridge_routes'
        # module globals (top-level import), not price_api.
        monkeypatch.setattr(br, "get_exchange_rate", _fail)

        resp = client.get("/exchange/price.json")
        assert resp.status_code == 503
