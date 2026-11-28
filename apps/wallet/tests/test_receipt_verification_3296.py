"""#3296 / AUDIT-WALLET-RECEIPT-ALL-VALID-IGNORES-SDK-POLICY-1 pins.

The wallet's ``all_valid`` used to be ``miner_valid and all(atts.valid)`` —
``all([])`` is True, so a miner-signed receipt with NO coordinator
attestation read as fully valid, and the SDK's ``policy_reasons``
(no trust set, missing attestation, job_id mismatch) were dropped. The
routes also fetched through owner-gated coordinator endpoints with an
``X-Api-Key`` the JWT dependency never accepts.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from aitbc_crypto.signing import ReceiptSigner

from wallet_app.api_rest import router
from wallet_app.deps import get_receipt_service, require_admin_api_key
from wallet_app.models import from_validation_result
from wallet_app.receipts.service import (
    ReceiptTrustNotConfigured,
    ReceiptUpstreamError,
    ReceiptVerifierService,
)

PAYLOAD = {
    "version": "1.0",
    "receipt_id": "rcpt-1",
    "job_id": "job-1",
    "provider": "miner-abc",
    "client": "client-xyz",
    "units": 1.0,
    "unit_type": "gpu_seconds",
    "price": 3.5,
    "started_at": 1700000000,
    "completed_at": 1700000005,
    "metadata": {"metrics": {"duration_ms": 5000}},
}


def _key_id(key: SigningKey) -> str:
    return base64.urlsafe_b64encode(key.verify_key.encode()).rstrip(b"=").decode()


def _sign(payload: dict[str, Any], key: SigningKey) -> dict[str, Any]:
    receipt = dict(payload)
    receipt["signature"] = ReceiptSigner(key.encode()).sign(payload)
    return receipt


def _attest(receipt: dict[str, Any], coord_key: SigningKey) -> dict[str, Any]:
    payload = {k: v for k, v in receipt.items() if k not in {"signature", "attestations"}}
    out = dict(receipt)
    out["attestations"] = [ReceiptSigner(coord_key.encode()).sign(payload)]
    return out


MINER_KEY = SigningKey.generate()
COORD_KEY = SigningKey.generate()
TRUST = frozenset({_key_id(MINER_KEY), _key_id(COORD_KEY)})


def _service(trusted: frozenset[str] | None = TRUST) -> ReceiptVerifierService:
    return ReceiptVerifierService("http://coordinator.test", "unused-api-key", trusted_key_ids=trusted)


def _feed(service: ReceiptVerifierService, receipts: list[dict[str, Any]]) -> None:
    """Bypass the HTTP layer — feed prepared payloads through the same
    iteration verify_latest/verify_history consume."""

    def _iter(job_id: str):
        yield from receipts

    service._iter_job_receipts = _iter  # type: ignore[method-assign]


class TestSdkVerdictIsTheWalletVerdict:
    def test_minersigned_receipt_without_attestation_is_not_all_valid(self):
        """The audit repro: miner-signed, zero attestations — the old
        ``all([])`` read True; the SDK verdict is False."""
        service = _service()
        _feed(service, [_sign(PAYLOAD, MINER_KEY)])
        result = service.verify_latest("job-1")
        assert result is not None
        assert result.all_valid is False
        assert "missing_coordinator_attestation" in result.policy_reasons
        # The response model surfaces the reasons too.
        model = from_validation_result(result)
        assert model.policy_reasons == result.policy_reasons
        assert model.all_valid is False

    def test_no_trust_set_refuses_to_verify(self):
        """TRUSTED_RECEIPT_KEY_IDS unset → fail closed, not a vacuous True."""
        service = _service(trusted=None)
        _feed(service, [_sign(PAYLOAD, MINER_KEY)])
        with pytest.raises(ReceiptTrustNotConfigured):
            service.verify_latest("job-1")
        with pytest.raises(ReceiptTrustNotConfigured):
            service.verify_history("job-1")

    def test_job_id_mismatch_fails_policy(self):
        """A receipt for another job fetched under this job_id is a policy
        failure, not a valid receipt."""
        service = _service()
        foreign = dict(PAYLOAD, job_id="job-OTHER")
        _feed(service, [_attest(_sign(foreign, MINER_KEY), COORD_KEY)])
        result = service.verify_latest("job-1")
        assert result is not None
        assert result.all_valid is False
        assert any(r.startswith("job_id_mismatch") for r in result.policy_reasons)

    def test_fully_attested_matching_receipt_verifies(self):
        service = _service()
        receipt = _attest(_sign(PAYLOAD, MINER_KEY), COORD_KEY)
        _feed(service, [receipt])
        result = service.verify_latest("job-1")
        assert result is not None
        assert result.all_valid is True
        assert result.policy_reasons == []

    def test_empty_feed_returns_none(self):
        service = _service()
        _feed(service, [])
        assert service.verify_latest("job-1") is None
        assert service.verify_history("job-1") == []


class TestExplorerFetch:
    """The client reads the public /v1/explorer/receipts feed — no auth
    header, offset pagination, ReceiptSummary.payload unwrapped."""

    def _client_for(self, handler) -> ReceiptVerifierService:
        service = _service()
        service._http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://coordinator.test")
        return service

    def test_fetch_uses_public_endpoint_without_api_key(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"jobId": "job-1", "items": [{"payload": PAYLOAD}]})

        service = self._client_for(handler)
        receipts, raw = service._get_receipts_page("job-1", 0)
        assert receipts == [PAYLOAD]
        assert raw == 1
        assert len(seen) == 1
        req = seen[0]
        assert req.url.path == "/v1/explorer/receipts"
        assert req.url.params["job_id"] == "job-1"
        assert "x-api-key" not in req.headers

    def test_pagination_advances_by_raw_rows(self):
        pages = [
            {"jobId": "job-1", "items": [{"payload": PAYLOAD}] * 200},
            {"jobId": "job-1", "items": [{"payload": PAYLOAD}]},
        ]
        offsets: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            offsets.append(int(request.url.params["offset"]))
            return httpx.Response(200, json=pages[len(offsets) - 1])

        service = self._client_for(handler)
        service._PAGE_SIZE = 200
        collected = list(service._iter_job_receipts("job-1"))
        assert len(collected) == 201
        assert offsets == [0, 200]

    def test_upstream_failure_raises_domain_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"detail": "down"})

        service = self._client_for(handler)
        with pytest.raises(ReceiptUpstreamError):
            service._get_receipts_page("job-1", 0)

    def test_transport_failure_raises_domain_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        service = self._client_for(handler)
        with pytest.raises(ReceiptUpstreamError):
            service._get_receipts_page("job-1", 0)


class TestReceiptRoutes:
    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        yield TestClient(app)

    def _override(self, app_client: TestClient, service: ReceiptVerifierService) -> None:
        app_client.app.dependency_overrides[get_receipt_service] = lambda: service
        app_client.app.dependency_overrides[require_admin_api_key] = lambda: None

    def test_route_returns_policy_reasons(self, client):
        service = _service()
        _feed(service, [_sign(PAYLOAD, MINER_KEY)])
        self._override(client, service)
        resp = client.get("/v1/receipts/job-1")
        assert resp.status_code == 200
        result = resp.json()["result"]
        assert result["all_valid"] is False
        assert "missing_coordinator_attestation" in result["policy_reasons"]

    def test_route_503_when_trust_set_missing(self, client):
        service = _service(trusted=None)
        self._override(client, service)
        resp = client.get("/v1/receipts/job-1")
        assert resp.status_code == 503

    def test_route_502_on_upstream_error(self, client):
        service = _service()

        def _boom(job_id: str):
            raise ReceiptUpstreamError("feed down")
            yield  # pragma: no cover - makes this a generator

        service._iter_job_receipts = _boom  # type: ignore[method-assign]
        self._override(client, service)
        resp = client.get("/v1/receipts/job-1")
        assert resp.status_code == 502
        resp = client.get("/v1/receipts/job-1/history")
        assert resp.status_code == 502

    def test_route_404_when_no_receipts(self, client):
        service = _service()
        _feed(service, [])
        self._override(client, service)
        resp = client.get("/v1/receipts/job-404")
        assert resp.status_code == 404
