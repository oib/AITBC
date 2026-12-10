"""#3264 pins: ComputeProvider market-offer plumbing.

The provider must talk to the market service (not the agent-coordinator),
keep the offer id the market returns, update via cancel+re-list (the market
has no PUT route), honour adjustment_frequency, and never run two pricing
loops.
"""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aitbc.exceptions import NetworkError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aitbc_agent.compute_provider import ComputeProvider, ResourceOffer  # noqa: E402


# #4540: market writes sign with the provider wallet — the suite's default
# provider carries throwaway key material so the plumbing tests exercise the
# signed shape rather than the loud refusal.
_TEST_WALLET_KEY = "0x" + "11" * 32
_TEST_CHAIN_ID = "ait-testchain"


def _provider(**kwargs) -> ComputeProvider:
    kwargs.setdefault("provider_private_key", _TEST_WALLET_KEY)
    kwargs.setdefault("chain_id", _TEST_CHAIN_ID)
    return ComputeProvider.create_provider(
        name="prov",
        capabilities={"compute_type": "gpu", "gpu_memory": 80, "max_concurrent_jobs": 2},
        pricing_model={},
        **kwargs,
    )


def _offer(offer_id: str | None = None) -> ResourceOffer:
    return ResourceOffer(
        provider_id="prov-1",
        compute_type="gpu",
        gpu_memory=80,
        supported_models=["m"],
        price_per_hour=Decimal("1.5"),
        availability_schedule={"always": True},
        max_concurrent_jobs=2,
        offer_id=offer_id,
    )


class TestMarketClientBinding:
    def test_market_client_defaults_to_market_port(self):
        provider = _provider()
        assert provider.market_client.base_url == "http://127.0.0.1:8102"
        # The registry client stays on the agent-coordinator.
        assert provider.http_client.base_url != provider.market_client.base_url

    def test_explicit_market_url_wins(self):
        provider = _provider(market_url="http://market.example:9999")
        assert provider.market_client.base_url == "http://market.example:9999"

    def test_market_service_url_env(self, monkeypatch):
        monkeypatch.setenv("MARKET_SERVICE_URL", "http://env-market:1234")
        provider = _provider()
        assert provider.market_client.base_url == "http://env-market:1234"


class TestOfferSubmission:
    def test_offer_resources_keeps_returned_offer_id(self):
        provider = _provider()
        provider.market_client.post = AsyncMock(return_value={"id": "offer-777"})

        async def _run():
            assert await provider.offer_resources(Decimal("2.5"), {"always": True}) is True

        asyncio.run(_run())
        offer = provider.current_offers[0]
        assert offer.offer_id == "offer-777"
        # The create went to the market route on the market client.
        args, kwargs = provider.market_client.post.await_args
        assert args[0] == "/v1/market/offers"
        # Payload speaks the MarketOffer schema, not the old invented keys.
        body = kwargs["json"]
        # #4540: provider is the signing wallet, the agent uuid rides in attributes.
        assert body["provider"] == body["signer_address"]
        assert body["attributes"]["provider_id"] == offer.provider_id
        assert body["capacity"] == 3
        assert body["price"] == "2.5"
        assert body["attributes"]["compute_type"] == "gpu"
        assert set(body) == {
            "provider",
            "capacity",
            "price",
            "price_per_hour",
            "attributes",
            "signer_address",
            "chain_id",
            "issued_at",
            "signature",
        }

    def test_offer_payload_has_no_invented_top_level_keys(self):
        provider = _provider()
        body = provider._offer_payload(_offer(), "0x0000000000000000000000000000000000000001")
        for invented in ("compute_type", "gpu_memory", "supported_models", "availability_schedule", "quality_guarantee"):
            assert invented not in body


class TestOfferUpdate:
    def test_update_cancels_then_relists_and_keeps_new_id(self):
        provider = _provider()
        offer = _offer(offer_id="old-1")
        calls = []

        async def _post(endpoint, **kwargs):
            calls.append(endpoint)
            return {"id": "new-2", "status": "cancelled"} if "cancel" in endpoint else {"id": "new-2"}

        provider.market_client.post = AsyncMock(side_effect=_post)
        asyncio.run(provider._update_market_offer(offer))

        assert calls == ["/v1/market/offers/old-1/cancel", "/v1/market/offers"]
        assert offer.offer_id == "new-2"

    def test_cancel_failure_does_not_duplicate_listing(self):
        provider = _provider()
        offer = _offer(offer_id="old-1")
        provider.market_client.post = AsyncMock(side_effect=NetworkError("booked"))

        # NetworkError on cancel -> warn and return; _update_market_offer must
        # not go on to create a second live offer.
        asyncio.run(provider._update_market_offer(offer))
        assert provider.market_client.post.await_count == 1
        assert offer.offer_id == "old-1"

    def test_update_without_offer_id_submits_new(self):
        provider = _provider()
        offer = _offer()
        provider.market_client.post = AsyncMock(return_value={"id": "fresh-1"})
        asyncio.run(provider._update_market_offer(offer))
        provider.market_client.post.assert_awaited_once()
        assert offer.offer_id == "fresh-1"


class TestDynamicPricing:
    def test_frequency_parsing(self):
        assert ComputeProvider._frequency_seconds("15min") == 900
        assert ComputeProvider._frequency_seconds("30s") == 30
        assert ComputeProvider._frequency_seconds("2h") == 7200
        assert ComputeProvider._frequency_seconds("900") == 900
        with pytest.raises(ValueError):
            ComputeProvider._frequency_seconds("soon")
        with pytest.raises(ValueError):
            ComputeProvider._frequency_seconds("5 fortnights")

    def test_invalid_frequency_refuses_enable(self):
        provider = _provider()

        async def _run():
            return await provider.enable_dynamic_pricing(Decimal("1.0"), adjustment_frequency="bogus")

        assert asyncio.run(_run()) is False
        assert provider._pricing_task is None

    def test_double_enable_starts_one_loop(self):
        provider = _provider()

        async def _run():
            assert await provider.enable_dynamic_pricing(Decimal("1.0"), adjustment_frequency="1h") is True
            first = provider._pricing_task
            assert await provider.enable_dynamic_pricing(Decimal("2.0"), adjustment_frequency="30min") is True
            assert provider._pricing_task is first
            assert not first.done()
            provider.dynamic_pricing["enabled"] = False
            first.cancel()

        asyncio.run(_run())

    def test_configured_frequency_reaches_sleep(self):
        provider = _provider()

        async def _run():
            assert await provider.enable_dynamic_pricing(Decimal("1.0"), adjustment_frequency="45s") is True
            assert provider.dynamic_pricing["adjustment_seconds"] == 45
            provider.dynamic_pricing["enabled"] = False
            provider._pricing_task.cancel()

        asyncio.run(_run())
