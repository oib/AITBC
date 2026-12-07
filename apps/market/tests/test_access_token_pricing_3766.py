"""#3766 WHISPER-DURATION-CAP-TRUSTS-CONTAINER-HEADER-1 (market half):

The CLI sizes a whisper job's escrow from the container's *declared*
duration, which the buyer controls — a WebM whose header says 60 s locks
~1 minute while decoding 30. Settlement then clamps the attested cost to
that lock, so the provider eats the difference.

The shop gate can only refuse decoded audio that costs more than was paid
if the verify response carries the locked amount and the offer's unit
price. These pins assert ``get_market_job_access_token`` now returns
``escrow_amount`` / ``unit_price`` / ``price_unit`` alongside the job
record, resolved from the offer's ``SoftwareService`` row — and ``None``
when no priced row exists (older behaviour, no refusal possible).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from market_service.domain.market import SoftwareService
from market_service.services.market_service import MarketService
from market_service.storage import get_session_context

from .test_access_token_escrow_bind_2322 import BUYER, PROVIDER, _EscrowStub, _locked_escrow

pytestmark = pytest.mark.asyncio


async def _seed_priced_job(*, tag: str, with_service: bool = True, model: str = "base") -> tuple[str, str, str]:
    """QUEUED whisper job + access creds + locked-eligible payment, plus an
    optional SoftwareService row carrying the offer's unit price."""
    async with get_session_context() as session:
        svc = MarketService(session)
        if with_service:
            session.add(
                SoftwareService(
                    service_type="whisper",
                    model=model,
                    price=Decimal("0.5"),
                    price_unit="per_audio_min",
                    plugin_id=f"plug_{tag}",
                    provider_address=PROVIDER,
                )
            )
        created = await svc.create_market_job(
            {
                "service_type": "whisper",
                "model": model,
                "plugin_id": f"plug_{tag}",
                "buyer_address": BUYER,
                "provider_address": PROVIDER,
                "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
                "payload": {
                    "cid": "QmTest",
                    "access_key": f"ak_{tag}",
                    "access_secret": f"sec_{tag}",
                },
                "payment": {"amount": "2.5"},
            }
        )
        job_id = created["job_id"]
    return job_id, f"ak_{tag}", f"sec_{tag}"


async def test_verify_response_carries_lock_and_unit_price() -> None:
    job_id, ak, secret = await _seed_priced_job(tag="priced")
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub({job_id: _locked_escrow(amount="2.5")})  # type: ignore[assignment]
        tok = await svc.get_market_job_access_token(ak, secret)
    assert tok is not None
    assert tok["job_id"] == job_id
    # The fields the gated service needs to bound decoded work by what was
    # actually paid: 2.5 locked / 0.5 per audio-minute = 5 covered minutes.
    assert Decimal(str(tok["escrow_amount"])) == Decimal("2.5")
    assert Decimal(str(tok["unit_price"])) == Decimal("0.5")
    assert tok["price_unit"] == "per_audio_min"
    # #4384: the offer's service_type rides the verify response so the shop
    # gate can bind the token to the unit's service allowlist.
    assert tok["service_type"] == "whisper"


async def test_verify_response_pricing_fields_none_without_service_row() -> None:
    """No SoftwareService row -> the fields are None, never an error: a
    service that cannot price per-minute simply keeps prior behaviour."""
    # A model no SoftwareService row lists — the shared session DB keeps the
    # priced row from the sibling test, so the fallback must not match it.
    job_id, ak, secret = await _seed_priced_job(tag="unpriced", with_service=False, model="unlisted")
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub({job_id: _locked_escrow(amount="2.5")})  # type: ignore[assignment]
        tok = await svc.get_market_job_access_token(ak, secret)
    assert tok is not None
    assert tok["escrow_amount"] is not None  # the lock is always known
    assert tok["unit_price"] is None
    assert tok["price_unit"] is None
    # #4384: no priced row -> service_type is None, never the caller-writable
    # job column — the gate fails closed on it.
    assert tok["service_type"] is None


async def test_verify_model_comes_from_offer_not_job_row() -> None:
    """#4042: ``model`` in the verify response is the offer's listed model.

    ``MarketJob.model`` is caller-writable — a job minted for a cheap offer
    could name an expensive model and the old response echoed it back, so
    the gate bound the request to the caller's claim instead of what was
    paid for. The response must carry the SoftwareService row's model."""
    async with get_session_context() as session:
        svc = MarketService(session)
        session.add(
            SoftwareService(
                service_type="ollama",
                model="llama3.2:3b",
                price=Decimal("0.01"),
                price_unit="per_1k_tokens",
                offer_id="offer_cheap",
                plugin_id="plug_cheap",
                provider_address=PROVIDER,
            )
        )
        created = await svc.create_market_job(
            {
                "service_type": "ffmpeg",  # caller-writable claim — the offer row says ollama
                "model": "llama3.2:70b",  # caller-writable claim
                "offer_id": "offer_cheap",
                "plugin_id": "plug_cheap",
                "buyer_address": BUYER,
                "provider_address": PROVIDER,
                "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
                "payload": {
                    "cid": "QmTest",
                    "access_key": "ak_modelbind",
                    "access_secret": "sec_modelbind",
                },
                "payment": {"amount": "2.5"},
            }
        )
        job_id = created["job_id"]
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub({job_id: _locked_escrow(amount="2.5")})  # type: ignore[assignment]
        tok = await svc.get_market_job_access_token("ak_modelbind", "sec_modelbind")
    assert tok is not None
    assert tok["model"] == "llama3.2:3b"
    # #4384: service_type comes from the same offer row, not the job claim.
    assert tok["service_type"] == "ollama"


async def test_verify_model_none_without_service_row() -> None:
    """#4042: no resolvable offer service -> model is None (gate fails closed),
    never the caller-writable job column."""
    job_id, ak, secret = await _seed_priced_job(tag="nomodelsvc", with_service=False, model="unlisted-x")
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub({job_id: _locked_escrow(amount="2.5")})  # type: ignore[assignment]
        tok = await svc.get_market_job_access_token(ak, secret)
    assert tok is not None
    assert tok["model"] is None
