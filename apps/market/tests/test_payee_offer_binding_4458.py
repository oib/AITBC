"""#4458 MARKET-PAYEE-OFFER-BIND-1: the escrow payee is the offer's provider.

``MarketJob.provider_address`` is caller-writable at ``POST
/v1/market/jobs``. Before the fix every escrow proof compared the locked
escrow's ``provider`` against that column — so a buyer could register a
token job naming their own second wallet, lock the escrow to it, be
served by the offer-listed provider P (the shop gate verified the lock
against the same writable column), and settle the payment back to
themselves: free work.

Pinned here:

* creation refuses a token record (``payload.access_key``) bound to an
  offer whose ``provider_address`` is missing or differs from the
  offer's ``SoftwareService`` provider — ``JobProviderBindingError``
  (the route maps it to 422);
* non-token offer-bound jobs and token jobs on offers with no local
  ``SoftwareService`` row are unaffected (no authority to bind);
* every escrow proof compares the lock's provider with the OFFER
  provider, never the job column — token verify, pin-confirm's
  pending->escrowed flip, the #2348 sweeper adoption, and the
  settle-tx payee binding — including on legacy rows whose job column
  disagrees with the offer;
* an offer-bound lock with no ``provider`` field at all is a mismatch,
  not a skip.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from market_service.domain.market import MarketJob, MarketJobPayment, SoftwareService
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import JobProviderBindingError, MarketService
from market_service.services.market_service.shared import offer_provider_address
from market_service.storage import get_session_context

from .test_access_token_escrow_bind_2322 import BUYER, PROVIDER, _EscrowStub, _locked_escrow
from .test_market_job_sweeper import StubRPC

pytestmark = pytest.mark.asyncio

OFFER_PROVIDER = "0x" + "44" * 20
ATTACKER = "0x" + "55" * 20
OTHER = "0x" + "66" * 20
OFFER_ID = "offer_4458"
AMOUNT = "2.5"


async def _seed_offer(*, provider_address: str = OFFER_PROVIDER, offer_id: str = OFFER_ID) -> None:
    """Idempotent: the suite shares one test DB, so re-seeding an offer_id
    replaces the prior row instead of colliding on plugin_id."""
    from sqlmodel import col, select

    async with get_session_context() as session:
        stmt = select(SoftwareService).where(
            (col(SoftwareService.offer_id) == offer_id) | (col(SoftwareService.plugin_id) == f"plug_{offer_id}")
        )
        for row in (await session.execute(stmt)).scalars().all():
            await session.delete(row)
        session.add(
            SoftwareService(
                service_type="whisper",
                model="base",
                price=Decimal("0.5"),
                price_unit="per_audio_min",
                plugin_id=f"plug_{offer_id}",
                offer_id=offer_id,
                provider_address=provider_address,
            )
        )
        await session.commit()


async def _create_job(
    svc: MarketService,
    *,
    tag: str,
    offer_id: str | None = OFFER_ID,
    provider_address: str | None = OFFER_PROVIDER,
    access_key: bool = True,
    payment_status: str = "pending",
) -> str:
    payload: dict = {"cid": "QmTest"}
    if access_key:
        payload["access_key"] = f"ak_{tag}"
        payload["access_secret"] = f"sec_{tag}"
    data: dict = {
        "service_type": "whisper",
        "model": "base",
        "buyer_address": BUYER,
        "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
        "payload": payload,
        "payment": {"amount": AMOUNT},
    }
    if offer_id is not None:
        data["offer_id"] = offer_id
    if provider_address is not None:
        data["provider_address"] = provider_address
    created = await svc.create_market_job(data)
    job_id = created["job_id"]
    if payment_status != "pending":
        job = await svc.session.get(MarketJob, job_id)
        payment = await svc.session.get(MarketJobPayment, job.payment_id)
        payment.status = payment_status
        payment.updated_at = datetime.now(UTC).replace(tzinfo=None)
        svc.session.add(payment)
        await svc.session.commit()
    return job_id


async def _verify(ak: str, secret: str, rpc: _EscrowStub) -> dict | None:
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = rpc  # type: ignore[assignment]
        return await svc.get_market_job_access_token(ak, secret)


async def _set_job_provider(job_id: str, provider_address: str) -> None:
    """Simulate a pre-fix / bypassed row whose caller-writable column
    disagrees with the offer's provider."""
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        job.provider_address = provider_address
        session.add(job)
        await session.commit()


# ---------------------------------------------------------------------------
# Creation-time refusal (the 422 half)
# ---------------------------------------------------------------------------


async def test_token_job_with_foreign_provider_refused_at_creation() -> None:
    await _seed_offer()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(JobProviderBindingError, match="offer's provider"):
            await _create_job(svc, tag="creforeign", provider_address=ATTACKER)


async def test_token_job_with_missing_provider_refused_at_creation() -> None:
    await _seed_offer()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(JobProviderBindingError, match="offer's provider"):
            await _create_job(svc, tag="cremissing", provider_address=None)


async def test_token_job_with_offer_provider_accepted() -> None:
    """The honest ``market run`` shape: provider_address IS the offer's."""
    await _seed_offer()
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="crehonest")
    assert job_id


async def test_non_token_job_may_name_any_provider() -> None:
    """No access_key -> no shop token -> the column stays caller-writable;
    the escrow proofs still bind the lock's provider to the offer."""
    await _seed_offer()
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="crenontoken", access_key=False, provider_address=ATTACKER)
    assert job_id


async def test_token_job_on_offer_without_local_row_unbound() -> None:
    """On-chain-only offers have no SoftwareService authority — the job
    column remains the only binding (status quo)."""

    class _OfferRPC:
        async def get_offer(self, offer_id: str):
            return {"offer_id": offer_id} if offer_id == "gpu_offer_x" else None

        async def query_transactions(self, **kwargs):
            return []

    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _OfferRPC()  # type: ignore[assignment]
        job_id = await _create_job(svc, tag="creonchain", offer_id="gpu_offer_x", provider_address=ATTACKER)
    assert job_id


async def test_offer_provider_address_lookup() -> None:
    """The shared resolver: unique row -> (provider, 'resolved');
    none -> 'absent'; #4465: ambiguous/error statuses fail closed."""
    await _seed_offer()
    async with get_session_context() as session:
        assert await offer_provider_address(session, OFFER_ID) == (OFFER_PROVIDER, "resolved")
        assert await offer_provider_address(session, "no_such_offer") == (None, "absent")
        assert await offer_provider_address(session, None) == (None, "absent")
        assert await offer_provider_address(session, "") == (None, "absent")


# ---------------------------------------------------------------------------
# Token-verify proof: lock provider binds the OFFER, never the job column
# ---------------------------------------------------------------------------


async def test_lock_naming_job_column_but_not_offer_provider_denied() -> None:
    """The exploit: legacy row whose caller-writable column says ATTACKER,
    lock pays ATTACKER — under the old check this passed; the offer's
    provider is OFFER_PROVIDER so the token must be denied."""
    await _seed_offer()
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="exploit")
    await _set_job_provider(job_id, ATTACKER)
    rpc = _EscrowStub({job_id: _locked_escrow(amount=AMOUNT, provider=ATTACKER)})
    assert await _verify("ak_exploit", "sec_exploit", rpc) is None


async def test_lock_naming_offer_provider_allowed_despite_job_column() -> None:
    """Same legacy row, but the lock honestly pays the offer's provider —
    the token verifies, proving the binding follows the offer."""
    await _seed_offer(offer_id="offer_4458b")
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="honestcol", offer_id="offer_4458b")
    await _set_job_provider(job_id, ATTACKER)
    rpc = _EscrowStub({job_id: _locked_escrow(amount=AMOUNT, provider=OFFER_PROVIDER)})
    tok = await _verify("ak_honestcol", "sec_honestcol", rpc)
    assert tok is not None
    assert tok["job_id"] == job_id


async def test_offer_bound_lock_without_provider_field_denied() -> None:
    """provider_required: an offer-bound lock that names no provider is a
    mismatch, not a skip — the payee must be explicit."""
    await _seed_offer(offer_id="offer_4458c")
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="noprov", offer_id="offer_4458c")
    escrow = _locked_escrow(amount=AMOUNT)
    escrow.pop("provider")
    rpc = _EscrowStub({job_id: escrow})
    assert await _verify("ak_noprov", "sec_noprov", rpc) is None


async def test_non_offer_job_keeps_optional_provider_semantics() -> None:
    """No offer binding -> the job column still binds with the legacy
    skip-absent rule (unchanged behaviour for non-offer jobs)."""
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="nooffer", offer_id=None, provider_address=PROVIDER)
    escrow = _locked_escrow(amount=AMOUNT, provider=PROVIDER)
    rpc = _EscrowStub({job_id: escrow})
    tok = await _verify("ak_nooffer", "sec_nooffer", rpc)
    assert tok is not None


# ---------------------------------------------------------------------------
# Pin-confirm proof (_require_locked_escrow)
# ---------------------------------------------------------------------------


async def test_pin_confirm_refuses_lock_paying_foreign_provider() -> None:
    """pending->escrowed must not flip on a lock that pays anyone but the
    offer's provider — even when the job column agrees with the lock."""
    await _seed_offer(offer_id="offer_4458d")
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="pinforeign", offer_id="offer_4458d")
    await _set_job_provider(job_id, ATTACKER)
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub(  # type: ignore[assignment]
            {job_id: _locked_escrow(amount=AMOUNT, provider=ATTACKER)}
        )
        with pytest.raises(ValueError, match="provider"):
            await svc.confirm_market_job_pin(job_id)


async def test_pin_confirm_flips_on_lock_paying_offer_provider() -> None:
    await _seed_offer(offer_id="offer_4458e")
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="pinhonest", offer_id="offer_4458e")
    await _set_job_provider(job_id, ATTACKER)
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub(  # type: ignore[assignment]
            {job_id: _locked_escrow(amount=AMOUNT, provider=OFFER_PROVIDER)}
        )
        result = await svc.confirm_market_job_pin(job_id)
    assert result["payment_status"] == "escrowed"


# ---------------------------------------------------------------------------
# #2348 sweeper adoption
# ---------------------------------------------------------------------------


async def test_sweeper_adoption_binds_offer_provider() -> None:
    """A pending payment flips to escrowed only when the lock pays the
    offer's provider — a lock paying the job column's (attacker's)
    address must stay pending."""
    await _seed_offer(offer_id="offer_4458f")
    async with get_session_context() as session:
        service = MarketService(session)
        created = await service.create_market_job(
            {
                "service_type": "whisper",
                "model": "base",
                "offer_id": "offer_4458f",
                "buyer_address": BUYER,
                "provider_address": OFFER_PROVIDER,
                "payload": {"cid": "QmTest"},
                "payment": {"amount": AMOUNT},
            }
        )
        job_id = created["job_id"]
    # Simulate the legacy mismatched column + a self-dealt lock.
    await _set_job_provider(job_id, ATTACKER)

    rpc = StubRPC()
    # The suite shares one DB — other tests' pending payments can fill the
    # default batch of 50 ahead of this job, so size it to see every row.
    sweeper = MarketJobSweeper(batch_size=10000, rpc_client=rpc, session_factory=lambda: get_session_context())
    rpc.escrow_rows[job_id] = {
        "state": "locked",
        "amount": AMOUNT,
        "buyer": BUYER,
        "provider": ATTACKER,
    }
    counts = await sweeper.sweep_once()
    assert counts["adopted"] == 0
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "pending"

    # The honest lock — provider = offer's provider — adopts.
    rpc.escrow_rows[job_id]["provider"] = OFFER_PROVIDER
    counts = await sweeper.sweep_once()
    assert counts["adopted"] == 1
    async with get_session_context() as session:
        job = await session.get(MarketJob, job_id)
        payment = await session.get(MarketJobPayment, job.payment_id)
        assert payment.status == "escrowed"


# ---------------------------------------------------------------------------
# Settle-tx payee binding (_require_confirmed_settle_tx)
# ---------------------------------------------------------------------------


def _settle_tx(job_id: str, *, provider_addr: str) -> dict:
    return {
        "status": "confirmed",
        "type": "ESCROW_RELEASE",
        "payload": {
            "job_id": job_id,
            "provider_escrow_addr": provider_addr,
            "buyer_escrow_addr": BUYER,
        },
        "recipient": provider_addr,
    }


async def test_release_settle_tx_pays_offer_provider_not_job_column() -> None:
    """Legacy mismatched row: a release tx paying the OFFER provider is
    the valid settlement; one echoing the job column's attacker address
    is refused."""
    await _seed_offer(offer_id="offer_4458g")
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="settle", offer_id="offer_4458g")
    await _set_job_provider(job_id, ATTACKER)

    class _TxRPC:
        def __init__(self, tx: dict) -> None:
            self.tx = tx

        async def get_transaction(self, tx_hash: str, chain_id: str | None = None):
            return self.tx

    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)
        svc._rpc_client = _TxRPC(_settle_tx(job_id, provider_addr=OFFER_PROVIDER))  # type: ignore[assignment]
        tx = await svc._require_confirmed_settle_tx("0xrelease", job, "ESCROW_RELEASE")
        assert tx["payload"]["provider_escrow_addr"] == OFFER_PROVIDER

    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)
        svc._rpc_client = _TxRPC(_settle_tx(job_id, provider_addr=ATTACKER))  # type: ignore[assignment]
        with pytest.raises(ValueError, match="payee"):
            await svc._require_confirmed_settle_tx("0xrelease", job, "ESCROW_RELEASE")


async def test_non_offer_job_settle_tx_keeps_job_column_binding() -> None:
    """No offer -> provider side still binds the job column (status quo)."""
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag="settlenooffer", offer_id=None, provider_address=PROVIDER)

    class _TxRPC:
        async def get_transaction(self, tx_hash: str, chain_id: str | None = None):
            return {
                "status": "confirmed",
                "type": "ESCROW_RELEASE",
                "payload": {
                    "job_id": job_id,
                    "provider_escrow_addr": PROVIDER,
                    "buyer_escrow_addr": BUYER,
                },
                "recipient": PROVIDER,
            }

    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)
        svc._rpc_client = _TxRPC()  # type: ignore[assignment]
        await svc._require_confirmed_settle_tx("0xrelease", job, "ESCROW_RELEASE")
