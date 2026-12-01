"""A job priced below the payment API's floor is refused at submit (#3125).

PAYMENT-FLOOR-WEDGE-1: ``JobPaymentCreate``/``PaymentRequest`` reject amounts
< 0.0001 AITBC, so a job created below that floor could never secure its
escrow — it sat pending until TTL. ``_require_payment_floor`` refuses the
submission symmetrically, after offer resolution so an offer-priced
sub-floor total is caught too (``model_copy`` bypasses schema validators).
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from coordinator_api.contexts.infrastructure.routers import client as client_router
from coordinator_api.schemas import JobCreate


def _job(payload_type: str = "inference", amount: Decimal | None = None, **kw) -> JobCreate:
    return JobCreate(payload={"type": payload_type}, payment_amount=amount, **kw)


@pytest.mark.parametrize("amount", [Decimal("0.00005"), Decimal("0.00000001"), Decimal("0.00009999")])
def test_a_sub_floor_price_is_refused(amount: Decimal) -> None:
    with pytest.raises(HTTPException) as exc:
        client_router._require_payment_floor(_job(amount=amount))
    assert exc.value.status_code == 422
    assert "minimum payable amount" in exc.value.detail


@pytest.mark.parametrize(
    "amount",
    [
        None,  # unpriced — the market quote flow prices at purchase
        Decimal("0"),
        Decimal("-1"),  # non-positive stays on the unpriced path
        Decimal("0.0001"),  # exactly at the floor pays
        Decimal("0.00010001"),
        Decimal("2.5"),
    ],
)
def test_floor_boundary_and_unpriced_amounts_pass(amount: Decimal | None) -> None:
    client_router._require_payment_floor(_job(amount=amount))


@pytest.mark.asyncio
async def test_an_offer_priced_sub_floor_total_is_refused(monkeypatch) -> None:
    """offer_id + no payment_amount: quote.total lands via model_copy, which
    bypasses schema validators — the floor check must still see it."""
    quote = SimpleNamespace(
        offer_id="cheap-offer",
        provider_address="0xProvider",
        total=Decimal("0.00005"),
        describe=lambda: "0.00005 AIT x 1",
    )

    async def fake_resolve(offer_id, quantity):
        return quote

    monkeypatch.setattr(client_router, "resolve_offer", fake_resolve)
    req = JobCreate(payload={"type": "inference"}, offer_id="cheap-offer")

    priced, _ = await client_router._apply_offer_quote(req)
    assert priced.payment_amount == Decimal("0.00005")

    with pytest.raises(HTTPException) as exc:
        client_router._require_payment_floor(priced)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_submit_refuses_a_sub_floor_job_before_touching_the_database() -> None:
    # session=None: the refusal must come before JobService is built.
    with pytest.raises(HTTPException) as exc:
        await client_router._submit_job_impl(
            _job(amount=Decimal("0.00005")),
            None,
            {"sub": "client-1"},  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 422
