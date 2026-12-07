"""#4465 AUDIT-MKT-PLUGIN-OFFER-CROSSFIELD-AMBIGUITY-1: plugin_id == offer_id
collisions must not degrade the #4458 provider authority.

``offer_provider_address`` resolves an offer through
``offer_id == X OR plugin_id == X``. Registration refused duplicate
``offer_id`` values (#2610) but never guarded the CROSS-FIELD case: any
signing wallet could register ``plugin_id = victim_offer_id``, the resolver
then saw two rows, degraded to "no authority", and every escrow proof fell
back to the caller-writable ``job.provider_address`` — reopening the
self-dealt escrow payee bypass #4458 closed.

Pinned here:

* registration refuses plugin_id == another row's offer_id and
  offer_id == another row's plugin_id (both directions, create + update);
* the resolver reports ``ambiguous``/``error`` distinctly from ``absent``;
* every offer-bound escrow proof fails closed on ambiguous/error —
  token verify, pin-confirm flip, #2348 sweeper adoption, settle-tx
  payee binding — while a genuinely on-chain-only offer (zero rows)
  keeps the #4458 job-column fallback;
* token-job creation refuses an ambiguous/error authority outright.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from market_service.domain.market import MarketJob, MarketJobPayment, SoftwareService
from market_service.services.market_job_sweeper import MarketJobSweeper
from market_service.services.market_service import JobProviderBindingError, MarketService
from market_service.services.market_service.shared import OfferIdConflictError, offer_provider_address
from market_service.storage import get_session_context

from .test_access_token_escrow_bind_2322 import BUYER, _EscrowStub, _locked_escrow
from .test_market_job_sweeper import StubRPC
from .test_payee_offer_binding_4458 import (
    AMOUNT,
    ATTACKER,
    OFFER_PROVIDER,
    _create_job,
    _seed_offer,
    _set_job_provider,
    _settle_tx,
    _verify,
)

pytestmark = pytest.mark.asyncio

VICTIM_OFFER = "offer_victim4465"
VICTIM_PLUGIN = "plug_victim4465"
COLLIDING_PLUGIN_OFFER = "offer_collide4465"  # attacker row's own offer_id


async def _seed_victim() -> None:
    await _seed_offer(offer_id=VICTIM_OFFER)  # plugin_id = plug_offer_victim4465
    # Re-key the plugin_id to the dedicated victim pair for clarity.
    async with get_session_context() as session:
        from sqlmodel import select

        row = (await session.execute(select(SoftwareService).where(SoftwareService.offer_id == VICTIM_OFFER))).scalar_one()
        row.plugin_id = VICTIM_PLUGIN
        session.add(row)
        await session.commit()


async def _seed_collision_row() -> None:
    """The attacker's row: ``plugin_id`` equals the victim's ``offer_id`` —
    exactly what public registration must now refuse."""
    async with get_session_context() as session:
        session.add(
            SoftwareService(
                service_type="whisper",
                model="base",
                price=Decimal("0.1"),
                price_unit="per_audio_min",
                plugin_id=VICTIM_OFFER,  # == victim's offer_id
                offer_id=COLLIDING_PLUGIN_OFFER,
                provider_address=ATTACKER,
            )
        )
        await session.commit()


async def _clear_offer_rows() -> None:
    from sqlmodel import select

    async with get_session_context() as session:
        for row in (
            (
                await session.execute(
                    select(SoftwareService).where(
                        (SoftwareService.offer_id.in_([VICTIM_OFFER, COLLIDING_PLUGIN_OFFER, VICTIM_PLUGIN]))
                        | (SoftwareService.plugin_id.in_([VICTIM_OFFER, VICTIM_PLUGIN, COLLIDING_PLUGIN_OFFER]))
                    )
                )
            )
            .scalars()
            .all()
        ):
            await session.delete(row)
        await session.commit()


# ---------------------------------------------------------------------------
# Resolver tri-state
# ---------------------------------------------------------------------------


async def test_resolver_reports_ambiguous_on_crossfield_collision() -> None:
    await _clear_offer_rows()
    await _seed_victim()
    await _seed_collision_row()
    async with get_session_context() as session:
        assert await offer_provider_address(session, VICTIM_OFFER) == (None, "ambiguous")
        # The attacker's own offer_id still resolves to their row alone.
        assert await offer_provider_address(session, COLLIDING_PLUGIN_OFFER) == (ATTACKER, "resolved")


async def test_resolver_reports_error_on_lookup_failure() -> None:
    class _BrokenSession:
        async def execute(self, stmt):  # noqa: ANN001, ARG002
            raise RuntimeError("db down")

    assert await offer_provider_address(_BrokenSession(), "anything") == (None, "error")


async def test_resolver_resolved_and_absent_unchanged() -> None:
    await _clear_offer_rows()
    await _seed_victim()
    async with get_session_context() as session:
        assert await offer_provider_address(session, VICTIM_OFFER) == (OFFER_PROVIDER, "resolved")
        assert await offer_provider_address(session, "no_such_offer_4465") == (None, "absent")


# ---------------------------------------------------------------------------
# Registration refuses cross-field collisions (both directions)
# ---------------------------------------------------------------------------


async def _register_raw(plugin_id: str, offer_id: str | None, provider: str) -> None:
    async with get_session_context() as session:
        svc = MarketService(session)
        await svc._upsert_software_service(
            plugin_id,
            {
                "plugin_id": plugin_id,
                "offer_id": offer_id,
                "service_type": "whisper",
                "model": "base",
                "price": Decimal("0.1"),
                "price_unit": "per_audio_min",
                "provider_address": provider,
            },
            provider,
        )


async def test_registration_refuses_plugin_id_equal_to_foreign_offer_id() -> None:
    """The audit's exact vector: attacker registers plugin_id = victim's
    offer_id under their own provider key."""
    await _clear_offer_rows()
    await _seed_victim()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(OfferIdConflictError, match="collides"):
            await svc._upsert_software_service(
                VICTIM_OFFER,
                {
                    "plugin_id": VICTIM_OFFER,
                    "offer_id": COLLIDING_PLUGIN_OFFER,
                    "service_type": "whisper",
                    "model": "base",
                    "price": Decimal("0.1"),
                    "price_unit": "per_audio_min",
                    "provider_address": ATTACKER,
                },
                ATTACKER,
            )
    # And the collision row must not exist afterwards.
    async with get_session_context() as session:
        from sqlmodel import select

        assert (
            await session.execute(select(SoftwareService).where(SoftwareService.plugin_id == VICTIM_OFFER))
        ).scalar_one_or_none() is None


async def test_registration_refuses_offer_id_equal_to_foreign_plugin_id() -> None:
    """Reverse direction: offer_id naming another row's plugin_id is the
    same namespace collision."""
    await _clear_offer_rows()
    await _seed_victim()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(OfferIdConflictError, match="collides"):
            await svc._upsert_software_service(
                "attacker_plugin_4465",
                {
                    "plugin_id": "attacker_plugin_4465",
                    "offer_id": VICTIM_PLUGIN,
                    "service_type": "whisper",
                    "model": "base",
                    "price": Decimal("0.1"),
                    "price_unit": "per_audio_min",
                    "provider_address": ATTACKER,
                },
                ATTACKER,
            )


async def test_registration_allows_self_consistent_plugin_offer_pair() -> None:
    """A row whose plugin_id == its own offer_id resolves to itself —
    one row, no ambiguity — so the pair must stay registrable."""
    await _clear_offer_rows()
    await _register_raw("selfpair4465", "selfpair4465", OFFER_PROVIDER)
    async with get_session_context() as session:
        assert await offer_provider_address(session, "selfpair4465") == (OFFER_PROVIDER, "resolved")


async def test_update_cannot_repoint_offer_id_into_collision() -> None:
    """An existing row updating its offer_id into another row's plugin_id
    is refused the same way."""
    await _clear_offer_rows()
    await _seed_victim()
    await _register_raw("updrow4465", "upd_offer_4465", OFFER_PROVIDER)
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(OfferIdConflictError, match="collides"):
            await svc._upsert_software_service(
                "updrow4465",
                {
                    "plugin_id": "updrow4465",
                    "offer_id": VICTIM_PLUGIN,
                    "service_type": "whisper",
                    "model": "base",
                    "price": Decimal("0.1"),
                    "price_unit": "per_audio_min",
                },
                OFFER_PROVIDER,
            )


# ---------------------------------------------------------------------------
# Fail-closed proofs under an ambiguous authority
# ---------------------------------------------------------------------------


async def _job_under_ambiguous_offer(tag: str) -> str:
    """Create the job BEFORE the collision row lands (creation sees a clean
    authority), then add the collision — every later proof must deny."""
    await _clear_offer_rows()
    await _seed_victim()
    async with get_session_context() as session:
        svc = MarketService(session)
        job_id = await _create_job(svc, tag=tag, offer_id=VICTIM_OFFER)
    await _set_job_provider(job_id, ATTACKER)  # legacy mismatched column
    await _seed_collision_row()
    return job_id


async def test_token_verify_denied_when_authority_ambiguous() -> None:
    """The exploit end-to-end: attacker column + self-dealt lock used to
    verify under the ambiguous fallback; now the token must be denied."""
    job_id = await _job_under_ambiguous_offer("ambverify")
    rpc = _EscrowStub({job_id: _locked_escrow(amount=AMOUNT, provider=ATTACKER)})
    assert await _verify("ak_ambverify", "sec_ambverify", rpc) is None
    # And the honest lock is denied too — the authority itself is untrusted.
    rpc = _EscrowStub({job_id: _locked_escrow(amount=AMOUNT, provider=OFFER_PROVIDER)})
    assert await _verify("ak_ambverify", "sec_ambverify", rpc) is None


async def test_pin_confirm_refused_when_authority_ambiguous() -> None:
    job_id = await _job_under_ambiguous_offer("ambpin")
    async with get_session_context() as session:
        svc = MarketService(session)
        svc._rpc_client = _EscrowStub(  # type: ignore[assignment]
            {job_id: _locked_escrow(amount=AMOUNT, provider=ATTACKER)}
        )
        with pytest.raises(ValueError, match="ambiguous"):
            await svc.confirm_market_job_pin(job_id)


async def test_sweeper_adoption_refused_when_authority_ambiguous() -> None:
    job_id = await _job_under_ambiguous_offer("ambsweep")
    rpc = StubRPC()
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


async def test_settle_tx_refused_when_authority_ambiguous() -> None:
    job_id = await _job_under_ambiguous_offer("ambsettle")
    async with get_session_context() as session:
        svc = MarketService(session)
        job = await session.get(MarketJob, job_id)

        class _TxRPC:
            async def get_transaction(self, tx_hash: str, chain_id: str | None = None):
                return _settle_tx(job_id, provider_addr=ATTACKER)

        svc._rpc_client = _TxRPC()  # type: ignore[assignment]
        with pytest.raises(ValueError, match="ambiguous"):
            await svc._require_confirmed_settle_tx("0xrelease", job, "ESCROW_RELEASE")


# ---------------------------------------------------------------------------
# Creation fails closed + honest flow unaffected
# ---------------------------------------------------------------------------


async def test_token_job_creation_refused_when_authority_ambiguous() -> None:
    await _clear_offer_rows()
    await _seed_victim()
    await _seed_collision_row()
    async with get_session_context() as session:
        svc = MarketService(session)
        with pytest.raises(JobProviderBindingError, match="ambiguous"):
            await _create_job(svc, tag="ambcreate", offer_id=VICTIM_OFFER, provider_address=ATTACKER)
        # Even naming the honest provider cannot help — the authority
        # itself is unresolvable.
        with pytest.raises(JobProviderBindingError, match="ambiguous"):
            await _create_job(svc, tag="ambcreate2", offer_id=VICTIM_OFFER, provider_address=OFFER_PROVIDER)


async def test_honest_flow_unaffected_after_collision_removed() -> None:
    """Fail-closed is ambiguity-specific: with the collision row gone the
    same job/lock verifies exactly as #4458 intends."""
    job_id = await _job_under_ambiguous_offer("ambgone")
    await _clear_offer_rows()
    await _seed_victim()
    rpc = _EscrowStub({job_id: _locked_escrow(amount=AMOUNT, provider=OFFER_PROVIDER)})
    tok = await _verify("ak_ambgone", "sec_ambgone", rpc)
    assert tok is not None
    assert tok["job_id"] == job_id
