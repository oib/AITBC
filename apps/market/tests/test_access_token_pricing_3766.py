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
