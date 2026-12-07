"""#4450 pins — shop-gate token registrations must name a resolvable offer.

Since #4384 the shop gate answers ``provider_address``/``service_type``/
``model`` from the job offer's ``SoftwareService`` row. A token record
(``payload.token_only`` or a ``payload.escrow_job_id`` alias) created with
no offer — the shape ``ai submit --type transcribe`` and ``agent task``
used to mint — verifies to all-None and the provider call 403s *after*
the buyer's escrow locked (AUDIT-LAND-SHOP-GATE-REFUSES-OFFERLESS-TOKEN-JOBS-1).

Pinned here:

- ``create_market_job`` refuses a token-marked job whose ``offer_id`` is
  empty or resolves no ``SoftwareService`` row —
  ``ShopTokenOfferUnresolvable`` -> HTTP 422;
- a token-marked job bound to a real offer (service row with a provider)
  still registers;
- ordinary jobs carrying ``access_key`` but no token markers are
  unaffected — they settle through the job path, not the shop gate.
"""

from __future__ import annotations

import uuid

import pytest
from market_service.domain.market import SoftwareService
from market_service.services.market_service import MarketService, ShopTokenOfferUnresolvable
from market_service.storage import get_session_context

BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20


@pytest.fixture
async def service() -> MarketService:
    async with get_session_context() as session:
        yield MarketService(session)


async def _register_whisper_offer(service: MarketService, offer_id: str | None = None) -> str:
    offer_id = offer_id or f"sw_offer_{uuid.uuid4().hex[:10]}"
    plugin_id = f"whisper-{uuid.uuid4().hex[:10]}"
    service.session.add(
        SoftwareService(
            service_type="whisper",
            model="base",
            offer_id=offer_id,
            plugin_id=plugin_id,
            provider_address=PROVIDER,
            price="0.01",
            price_unit="per_audio_min",
        )
    )
    await service.session.commit()
    return offer_id


def _token_job(offer_id: str | None = None, **payload_extra) -> dict:
    payload = {"access_key": f"ak-{uuid.uuid4().hex[:12]}", "access_secret": "s3cr3t", **payload_extra}
    return {
        "id": f"tokjob-{uuid.uuid4().hex[:12]}",
        "service_type": "whisper",
        "model": "base",
        "buyer_address": BUYER,
        "provider_address": PROVIDER,
        "offer_id": offer_id or "",
        "plugin_id": "",
        "payload": payload,
        "payment": {"amount": "1.0", "currency": "AITBC"},
    }


@pytest.mark.asyncio
async def test_token_only_without_offer_is_refused(service: MarketService) -> None:
    """The exact #4450 regression shape: token_only, empty offer_id."""
    with pytest.raises(ShopTokenOfferUnresolvable):
        await service.create_market_job(_token_job(token_only=True))


@pytest.mark.asyncio
async def test_escrow_alias_without_offer_is_refused(service: MarketService) -> None:
    """The ai-submit shape: payload.escrow_job_id alias, no token_only."""
    with pytest.raises(ShopTokenOfferUnresolvable):
        await service.create_market_job(_token_job(escrow_job_id="ai_job_123"))


@pytest.mark.asyncio
async def test_token_with_unresolvable_offer_is_refused(service: MarketService) -> None:
    await _register_whisper_offer(service)
    with pytest.raises(ShopTokenOfferUnresolvable):
        await service.create_market_job(_token_job(offer_id=f"sw_offer_{uuid.uuid4().hex[:10]}", token_only=True))


@pytest.mark.asyncio
async def test_token_only_with_resolvable_offer_registers(service: MarketService) -> None:
    offer_id = await _register_whisper_offer(service)
    job = _token_job(offer_id=offer_id, token_only=True, escrow_job_id="atask_1")
    result = await service.create_market_job(job)
    assert result["job_id"] == job["id"]


@pytest.mark.asyncio
async def test_token_with_offer_missing_model_is_refused(service: MarketService) -> None:
    """#4450: verify answers model from the same row — a service listing with
    no model mints a token the model-binding gate fails closed on."""
    offer_id = f"sw_offer_{uuid.uuid4().hex[:10]}"
    service.session.add(
        SoftwareService(
            service_type="whisper",
            model="",
            offer_id=offer_id,
            plugin_id=f"whisper-{uuid.uuid4().hex[:10]}",
            provider_address=PROVIDER,
            price="0.01",
            price_unit="per_audio_min",
        )
    )
    await service.session.commit()
    with pytest.raises(ShopTokenOfferUnresolvable):
        await service.create_market_job(_token_job(offer_id=offer_id, token_only=True))


async def test_plain_job_with_access_key_no_markers_unaffected(service: MarketService) -> None:
    """market run's registration carries access_key but no token markers —
    it settles through the job path and must not hit the new check."""
    job = _token_job()
    result = await service.create_market_job(job)
    assert result["job_id"] == job["id"]


def test_route_answers_422_for_offerless_token() -> None:
    """HTTP surface: the refusal is a 422, not a 400/500."""
    from fastapi.testclient import TestClient

    from market_service.main import app

    market_main = __import__("market_service.main", fromlist=["x"])
    market_main._market_user_key_auth.auth_enabled = True
    market_main._market_user_key_auth.expected_key = "test-market-key"
    market_main._market_operator_key_auth.auth_enabled = True
    market_main._market_operator_key_auth.expected_key = "test-operator-key"

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/v1/market/jobs",
            json=_token_job(token_only=True),
            headers={"X-Api-Key": "test-market-key"},
        )
    assert resp.status_code == 422, resp.text
    assert "offer" in resp.json()["error"].lower()
