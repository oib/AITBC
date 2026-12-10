"""#4540: the SDK compute-provider writer must produce the provider-signed
wire shape the market's create/cancel gates verify — the unsigned
uuid-provider shape it posted before can only ever 403."""

from __future__ import annotations

from decimal import Decimal

import pytest

from aitbc.crypto.crypto import generate_ethereum_private_key, derive_ethereum_address
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import NetworkError
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.market.offer_registration import offer_body_hash
from aitbc_agent.compute_provider import ComputeProvider, ResourceOffer

CHAIN = "ait-testchain"


def _provider(key: str | None = None, chain_id: str | None = CHAIN) -> ComputeProvider:
    return ComputeProvider.create_provider(
        name="p",
        capabilities={"compute_type": "gpu", "gpu_memory": 16, "max_concurrent_jobs": 2},
        pricing_model={},
        provider_private_key=key,
        chain_id=chain_id,
    )


def _offer(provider: ComputeProvider) -> ResourceOffer:
    return ResourceOffer(
        provider_id=provider.identity.id,
        compute_type="gpu",
        gpu_memory=16,
        supported_models=["m"],
        price_per_hour=Decimal("1.5"),
        availability_schedule={},
        max_concurrent_jobs=2,
    )


def test_signed_create_body_passes_the_market_gate_verification():
    key = generate_ethereum_private_key()
    address = canonical_address(derive_ethereum_address(key))
    provider = _provider(key)
    body = provider._signed_offer_body(_offer(provider))

    # The market's _offer_create_gate reconstruction: hash the received body
    # minus signature, verify the jobs-request message with the same binding.
    binding = {"offer_id": "", "provider": address, "offer_hash": offer_body_hash(body)}
    error, signer = verify_jobs_request_signature(
        signer_address=body.get("signer_address"),
        chain_id=body.get("chain_id"),
        issued_at=body.get("issued_at"),
        route="/v1/market/offers",
        signature=body.get("signature"),
        expected_chain_id=CHAIN,
        binding=binding,
    )
    assert error is None
    assert signer is not None
    assert canonical_address(signer) == address
    # provider field is the wallet, not the agent uuid; the uuid stays correlated.
    assert body["provider"] == address
    assert body["attributes"]["provider_id"] == provider.identity.id
    # no caller-chosen id — the market assigns them
    assert "id" not in body


def test_signed_cancel_body_passes_the_party_gate_verification():
    key = generate_ethereum_private_key()
    address = canonical_address(derive_ethereum_address(key))
    provider = _provider(key)
    body = provider._signed_cancel_body("offer-xyz")
    error, signer = verify_jobs_request_signature(
        signer_address=body.get("signer_address"),
        chain_id=body.get("chain_id"),
        issued_at=body.get("issued_at"),
        route="/v1/market/offers/offer-xyz/cancel",
        signature=body.get("signature"),
        expected_chain_id=CHAIN,
    )
    assert error is None
    assert signer is not None
    assert canonical_address(signer) == address


def test_missing_key_fails_loudly():
    provider = _provider(None)
    with pytest.raises(NetworkError, match="provider wallet key"):
        provider._signed_offer_body(_offer(provider))


def test_missing_chain_id_fails_loudly():
    key = generate_ethereum_private_key()
    provider = _provider(key, chain_id=None)
    provider.chain_id = ""
    with pytest.raises(NetworkError, match="chain id"):
        provider._signed_offer_body(_offer(provider))


def test_create_provider_threads_wallet_material():
    key = generate_ethereum_private_key()
    provider = ComputeProvider.create_provider(
        name="p",
        capabilities={},
        pricing_model={},
        provider_private_key=key,
        chain_id="c",
    )
    assert provider.provider_private_key == key
    assert provider.chain_id == "c"
