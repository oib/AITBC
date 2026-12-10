"""#4540: miner_management.create_market_offer must target the market
service with the provider-signed wire shape — the old coordinator-api POST
hit a route that does not exist (405) and the unsigned shape can only 403."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).parent.parent))

import miner_management as mm
from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.market.offer_registration import offer_body_hash

CHAIN = "ait-testchain"


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"id": "offer-1"}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def test_refuses_without_provider_key(monkeypatch):
    monkeypatch.delenv("AITBC_PROVIDER_PRIVATE_KEY", raising=False)
    out = mm.create_market_offer(miner_id="m1", price=Decimal("0.5"), api_key="k")
    assert out is not None
    assert "refused" in out["status"]
    assert "AITBC_PROVIDER_PRIVATE_KEY" in out["error"]


def test_posts_signed_shape_to_market_service(monkeypatch):
    key = generate_ethereum_private_key()
    address = canonical_address(derive_ethereum_address(key))
    monkeypatch.setenv("AITBC_PROVIDER_PRIVATE_KEY", key)
    monkeypatch.setenv("CHAIN_ID", CHAIN)
    monkeypatch.setenv("MARKET_SERVICE_URL", "http://market-test:8102")
    monkeypatch.setenv("MARKET_API_KEY", "market-key")
    state = SimpleNamespace(calls=[])

    def _post(url, headers=None, json=None, timeout=None, **kw):
        state.calls.append({"url": url, "headers": headers, "json": json})
        return _Resp()

    monkeypatch.setattr(mm.requests, "post", _post)
    out = mm.create_market_offer(miner_id="m1", price=Decimal("0.5"), api_key="k")
    assert out is not None
    assert "successfully" in out["status"]
    call = state.calls[0]
    # the market service, not the coordinator-api
    assert call["url"] == "http://market-test:8102/v1/market/offers"
    assert call["headers"]["X-Api-Key"] == "market-key"
    body = call["json"]
    assert body["provider"] == address
    assert body["attributes"]["miner_id"] == "m1"
    # the signature passes the market gate's own verification
    binding = {"offer_id": "", "provider": address, "offer_hash": offer_body_hash(body)}
    error, signer = verify_jobs_request_signature(
        signer_address=body["signer_address"],
        chain_id=body["chain_id"],
        issued_at=body["issued_at"],
        route="/v1/market/offers",
        signature=body["signature"],
        expected_chain_id=CHAIN,
        binding=binding,
    )
    assert error is None
    assert signer is not None
    assert canonical_address(signer) == address


def test_refuses_without_chain_id(monkeypatch):
    monkeypatch.setenv("AITBC_PROVIDER_PRIVATE_KEY", generate_ethereum_private_key())
    monkeypatch.delenv("AITBC_CHAIN_ID", raising=False)
    monkeypatch.delenv("CHAIN_ID", raising=False)
    out = mm.create_market_offer(miner_id="m1", price=Decimal("0.5"), api_key="k")
    assert out is not None
    assert "refused" in out["status"]
    assert "CHAIN_ID" in out["error"]
