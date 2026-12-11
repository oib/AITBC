"""Offer, bid, match, and analytics routes for the market service.

Extracted verbatim from ``main.py`` — route paths, methods, dependencies,
and handler bodies are unchanged; only the registration target moved from
``app`` to an ``APIRouter`` included by ``main``.
"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market import OfferStatus
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.market.offer_registration import offer_body_hash
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.json_utils import to_jsonable

from ..config import settings
from ..deps import get_market_service, get_matching_service, require_market_api_key
from ..domain.offer_status import try_to_offer_status
from ..gates import (
    _canonical_or_none,
    _is_operator,
    _party_or_operator_gate,
    _party_signature_precheck,
)
from ..operations import (
    _OPS_ERRORS,
    _begin_operation,
    _fail_operation,
    _get_operations_ledger,
    _reject_operation,
)
from ..services.escrow_lifecycle import (
    BID_ESCROW_AWAITING_LOCK,
    BID_ESCROW_CREATED,
    BID_ESCROW_LOCK_FAILED,
    ESCROW_CHAIN_FUNDED,
    ESCROW_CHAIN_UNKNOWN,
)
from ..services.market_service import (
    MAX_PAYMENT_AMOUNT,
    MarketService,
    match_reservation_ttl_seconds,
)
from ..services.matching_service import MatchingService

# Keep the historic logger name: caplog filters and log-schema checks key on
# "market_service.main".
logger = get_logger("market_service.main")

router = APIRouter()


@router.get("/v1/market/offers")
async def get_offers(
    svc: Annotated[MarketService, Depends(get_market_service)],
    status: str | None = None,
    region: str | None = None,
    gpu_model: str | None = None,
    chain_id: str | None = None,
) -> Any:
    """Get market offers (v0.6.6: optional chain_id filter)"""
    try:
        logger.info(
            "GET /v1/market/offers called with filters: status=%s, region=%s, gpu_model=%s, chain_id=%s",
            status,
            region,
            gpu_model,
            chain_id,
        )
        result = await svc.list_offers(status=status, region=region, gpu_model=gpu_model, chain_id=chain_id)
        logger.info("GET /v1/market/offers returned %s offers", len(result))
        return result
    except ValueError as e:
        # A status filter naming a state that does not exist. It used to return 200 and an
        # empty list, which reads as "no offers are in that state" rather than "there is no
        # such state" -- the same answer a typo gets and a real filter gets (V23-83).
        logger.info("Rejecting offer listing: %s", e)
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in GET /v1/market/offers: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/offers/{offer_id}")
async def get_offer(offer_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Get a specific market offer"""
    try:
        logger.info("GET /v1/market/offers/%s called", offer_id)
        result = await svc.get_offer(offer_id)
        if not result:
            # `get_offer` returns None for an offer that is not there, and this route used to
            # hand that straight back -- 200 with a body of `null`. Every other "not found" in
            # this service is a 404 with this exact body, including the three other callers of
            # this same method and the sibling `/offers/{id}/history` over the same resource.
            # A client that checked the status code got told the offer existed (V23-76).
            logger.info("GET /v1/market/offers/%s: not found", offer_id)
            return JSONResponse(status_code=404, content={"error": "Offer not found"})
        logger.info("GET /v1/market/offers/%s returned an offer", offer_id)
        # to_jsonable: the raw SQLModel would be float-cast by
        # jsonable_encoder on its Decimal price columns (#1635).
        return to_jsonable(result.model_dump(mode="python"))
    except Exception as e:
        logger.error("Error in GET /v1/market/offers/%s: %s: %s", offer_id, type(e).__name__, str(e))
        raise


# Lock-material keys a booking may carry for the escrow create (#4539).
# ``/rpc/escrow/create`` validates the lock thoroughly chain-side (type,
# buyer/provider/amount/job binding, signature), so the market forwards
# exactly these keys and nothing else from the booking body.
_LOCK_FORWARD_KEYS = ("lock_tx", "lock_signature", "lock_nonce", "lock_fee")


def escrow_lock_material(booking_data: dict[str, Any]) -> dict[str, Any]:
    """The buyer-signed escrow lock material in a booking body, if any.

    Only the buyer can produce the ESCROW_LOCK signature the chain escrow
    create requires — without one of these keys the create can only fail
    with "escrow lock is required", which is what the fire-and-forget
    background task hit on every booking before #4539.
    """
    return {k: booking_data[k] for k in _LOCK_FORWARD_KEYS if k in booking_data and booking_data[k] is not None}


def _int_parseable(value: Any) -> bool:
    try:
        int(value)
        return True
    except (TypeError, ValueError):
        return False


def _signed_lock_envelope(lock_tx: dict[str, Any]) -> bool:
    """True when a pre-built lock_tx carries the full signed envelope shape.

    The chain admission verifies the buyer signature over the canonical
    envelope — type/chain_id/from/to/amount/fee/nonce/payload plus the
    signature itself (``signature``, or the legacy ``sig`` alias the chain
    normalizes). An unsigned ``{"type": "ESCROW_LOCK"}`` stub is therefore
    guaranteed dead exactly like missing nonce material: mempool admission
    rejects it, but only after the booking has consumed the offer. The
    market does not verify the signature (the chain stays authoritative);
    it refuses envelope shapes that cannot even reach verification.
    """
    if not (lock_tx.get("signature") or lock_tx.get("sig")):
        return False
    if not isinstance(lock_tx.get("payload"), dict):
        return False
    return all(lock_tx.get(k) is not None for k in ("from", "to", "amount", "fee", "nonce", "chain_id"))


def lock_material_state(booking_data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Classify a booking body's lock material as complete/incomplete/absent (#4539).

    ``/rpc/escrow/create`` accepts exactly two lock shapes — a pre-built
    ``lock_tx`` object of type ESCROW_LOCK, or a ``lock_signature`` the
    chain rebuilds the envelope from, which requires ``lock_nonce`` (the
    nonce is inside the signed envelope and cannot be reconstructed) with
    an optional integer ``lock_fee``. Anything short of those is guaranteed
    dead chain-side, so the market must say so at the boundary, before the
    booking consumes the offer — a caller who learns only afterwards cannot
    correct the mistake through the same booking. The chain remains the
    authoritative validator of everything the market cannot check (the
    signature itself, the amount/buyer binding); this classification only
    filters shapes the chain is documented to reject outright.
    """
    material = escrow_lock_material(booking_data)
    if not material:
        return {}, "absent"
    lock_tx = material.get("lock_tx")
    if lock_tx is not None:
        if isinstance(lock_tx, dict) and lock_tx.get("type") == "ESCROW_LOCK" and _signed_lock_envelope(lock_tx):
            return material, "complete"
        return material, "incomplete"
    if material.get("lock_signature"):
        nonce = material.get("lock_nonce")
        fee = material.get("lock_fee")
        if nonce is not None and _int_parseable(nonce) and (fee is None or _int_parseable(fee)):
            return material, "complete"
    return material, "incomplete"


async def _create_escrow(
    job_id: str, buyer: str, provider: str, amount: Decimal, lock_material: dict[str, Any]
) -> tuple[bool, str]:
    """Synchronous escrow create — returns ``(ok, contract_id_or_error)`` (#4539).

    Runs inline after the booking commit so the response can state the
    escrow outcome honestly: the fire-and-forget shape this replaces
    reported ``lock_submitted`` + a pending contract id even when the chain
    rejected, timed out, or was unreachable, with the failure existing only
    in the journal. The booking itself is already committed either way —
    the return value only decides what the response says about the escrow.
    """
    try:
        headers = {"X-API-Key": settings.blockchain_rpc_api_key} if settings.blockchain_rpc_api_key else {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{settings.blockchain_rpc_url}/rpc/escrow/create",
                json={"job_id": job_id, "buyer": buyer, "provider": provider, "amount": str(amount), **lock_material},
                headers=headers,
            )
            if resp.status_code == 200:
                contract_id = str(resp.json().get("contract_id") or "")
                logger.info("Escrow created for job %s: %s", job_id, contract_id)
                return True, contract_id
            detail = resp.text[:300]
            logger.warning("Escrow creation for job %s returned %s: %s", job_id, resp.status_code, detail)
            return False, f"chain escrow create returned {resp.status_code}: {detail}"
    except _OPS_ERRORS as e:
        logger.warning("Escrow creation for job %s failed: %s", job_id, e)
        return False, f"escrow create failed: {type(e).__name__}: {e}"


async def _apply_escrow_outcome(
    svc: MarketService,
    result: dict[str, Any],
    buyer: Any,
    provider: Any,
    amount: Decimal,
    lock_material: dict[str, Any],
    lock_state: str,
) -> None:
    """Run the post-commit escrow create and persist the honest outcome (#4539/#4553).

    The chain call cannot share the market database transaction, so the
    booking commit first stamps the bid escrow-intended and this post-commit
    step records the outcome for gating and recovery. Chain truth remains
    authoritative; expiry re-probes it before treating the escrow as absent.
    """
    bid_id = result.get("bid_id")
    if not (bid_id and buyer and provider and amount.is_finite() and amount > 0):
        return
    contract_id: str | None = None
    error: str | None = None
    if lock_state != "complete":
        # Without buyer-signed lock material the escrow create can only fail —
        # the chain requires a lock_tx/lock_signature only the buyer can
        # produce. The retry endpoint is the authenticated recovery path.
        status = BID_ESCROW_AWAITING_LOCK
        result["escrow_status"] = status
    else:
        ok, detail = await _create_escrow(bid_id, buyer, provider, amount, lock_material)
        if ok:
            status = BID_ESCROW_CREATED
            contract_id = detail or None
            result["escrow_status"] = status
            result["escrow_contract_id"] = contract_id
        else:
            status = BID_ESCROW_LOCK_FAILED
            error = detail
            result["escrow_status"] = status
            result["escrow_error"] = detail
    await svc.record_bid_escrow_outcome(str(bid_id), status, contract_id=contract_id, error=error)


@router.post("/v1/market/offers/{offer_id}/book", dependencies=[Depends(require_market_api_key)])
async def book_offer(
    offer_id: str,
    booking_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Book/purchase a market offer"""
    key, attempt, early = await _begin_operation(request, "book_offer", {"offer_id": offer_id, "body": booking_data})
    if early is not None:
        return early
    try:
        logger.info("POST /v1/market/offers/%s/book called with data keys: %s", offer_id, booking_data.keys())
        # #1893: booking creates a bid + escrow naming the buyer — the buyer
        # wallet in the body is self-asserted, so it must be proven by a
        # signature (or the operator credential) before any offer state is
        # touched or escrow is created.
        buyer_canonical = _canonical_or_none(booking_data.get("wallet") or booking_data.get("buyer"))
        book_gate = await _party_or_operator_gate(
            request,
            booking_data,
            f"/v1/market/offers/{offer_id}/book",
            {buyer_canonical} if buyer_canonical else set(),
            action="book",
        )
        if book_gate is not None:
            return await _reject_operation(key, attempt, book_gate)
        # `svc.book_offer` signals both "no such offer" and "offer is not available" by
        # raising ValueError, and this handler re-raised both into a 500 -- so booking a
        # typo'd offer id looked like the service had fallen over (V23-81). Checked here in
        # the shape `cancel_offer` uses over the same resource: 404 for absent, 400 for the
        # wrong state, same body. The service keeps its ValueErrors as the backstop.
        offer = await svc.get_offer(offer_id)
        if not offer:
            return await _reject_operation(key, attempt, JSONResponse(status_code=404, content={"error": "Offer not found"}))
        if try_to_offer_status(offer.status) is not OfferStatus.AVAILABLE:
            return await _reject_operation(
                key,
                attempt,
                JSONResponse(status_code=400, content={"error": f"Offer is not available (status={offer.status})"}),
            )
        # #4539: lock material that is present but incomplete (signature
        # without nonce, nonce/fee alone, a non-ESCROW_LOCK lock_tx) is
        # guaranteed dead at the chain create — reject it here, BEFORE the
        # booking consumes the offer, so the caller can correct and retry.
        lock_material, lock_state = lock_material_state(booking_data)
        if lock_state == "incomplete":
            return await _reject_operation(
                key,
                attempt,
                JSONResponse(
                    status_code=400,
                    content={
                        "error": "incomplete escrow lock material: the chain accepts either a lock_tx object of type "
                        "ESCROW_LOCK, or lock_signature together with integer lock_nonce (and optional integer "
                        "lock_fee); partial material cannot create the escrow"
                    },
                ),
            )
        result = await svc.book_offer(offer_id, booking_data)
        logger.info("POST /v1/market/offers/%s/book completed", offer_id)
        buyer = booking_data.get("wallet") or booking_data.get("buyer")
        # #2618: escrow terms come from the authoritative rows — the offer's
        # provider and the accepted bid's price — never the request body,
        # which used to steer the on-chain escrow at a foreign provider for
        # a dust amount.
        provider = result.get("provider")
        # The booking already committed — a malformed amount must not turn a
        # successful booking into a 500, and a non-finite one must never reach
        # the on-chain escrow payload (svc.book_offer rejects these up front;
        # this is the belt-and-braces read of the same fields).
        try:
            amount = Decimal(str(result.get("price") or 0))
        except _OPS_ERRORS:
            amount = Decimal("0")
        await _apply_escrow_outcome(svc, result, buyer, provider, amount, lock_material, lock_state)
        if key:
            await _get_operations_ledger().complete_async(key, attempt, result)
        return result
    except ValueError as e:
        # The pre-check narrows the window but does not close it: another request can book
        # the offer between the two calls, and `svc.book_offer` raises `ValueError` again.
        # Every `ValueError` reachable from here is the caller's -- the service's two status
        # checks, plus `float(duration_hours)` over a request field -- so 400 is right for
        # all of them, and a race no longer reads as the service failing.
        #
        # Not `Decimal(price)`: that raises `InvalidOperation`, an `ArithmeticError`, and
        # still reaches the client as a 500. Left alone because the same conversion runs
        # again below on `amount`, after the bid has been committed, where answering 400
        # would deny a booking that happened.
        logger.info("Rejecting booking of offer %s: %s", offer_id, e)
        return await _reject_operation(key, attempt, JSONResponse(status_code=400, content={"error": str(e)}))
    except Exception as e:
        logger.error("Error in POST /v1/market/offers/%s/book: %s: %s", offer_id, type(e).__name__, str(e))
        await _fail_operation(key, attempt, type(e).__name__)
        raise


def _bid_expired(bid: Any) -> bool:
    """True for a bid already marked expired or past its naive-UTC TTL."""
    if bid.status == "expired":
        return True
    expires_at = bid.expires_at
    if expires_at is None:
        return False
    if expires_at.tzinfo is not None:
        expires_at = expires_at.replace(tzinfo=None)
    return bool(expires_at < datetime.now(UTC).replace(tzinfo=None))


async def _expired_bid_recovery_refusal(svc: MarketService, bid: Any) -> JSONResponse | None:
    """Allow an expired-bid create only as recovery of an already-live lock.

    Once the unpaid reservation lapsed, supplying fresh lock material must not
    re-arm the booking and move buyer funds. The one legitimate retry is the
    crash/timeout case where an ESCROW_LOCK is already sealed or mempool-live:
    the chain create is idempotent there and rebuilds/returns the escrow row
    without moving additional funds.
    """
    chain_state = await svc.probe_bid_escrow_state(bid)
    if chain_state == ESCROW_CHAIN_UNKNOWN:
        return JSONResponse(status_code=503, content={"error": "chain escrow state is unavailable; retry later"})
    if chain_state != ESCROW_CHAIN_FUNDED:
        return JSONResponse(
            status_code=400,
            content={"error": f"bid {bid.id} expired without a live escrow lock; not locking new funds"},
        )
    return None


async def _retry_bid_actor_error(
    svc: MarketService,
    bid_id: str,
    *,
    is_operator: bool,
    signer: str | None,
) -> tuple[Any | None, JSONResponse | None]:
    """Load the bid and enforce buyer/operator authorization for its retry."""
    bid = await svc.get_bid(bid_id)
    if bid is None:
        return None, JSONResponse(status_code=404, content={"error": "Bid not found"})
    if is_operator:
        return bid, None
    buyer = _canonical_or_none(bid.buyer)
    if buyer is None or signer != buyer:
        return None, JSONResponse(status_code=403, content={"error": "signer is not the bid buyer"})
    return bid, None


async def _retry_bid_state_error(svc: MarketService, bid: Any) -> JSONResponse | None:
    """Validate that this bid may attempt escrow creation now."""
    if bid.status == "completed":
        return JSONResponse(status_code=400, content={"error": "completed bids cannot retry escrow creation"})
    if bid.status not in {"pending", "expired"}:
        return JSONResponse(status_code=400, content={"error": f"bid is not retryable in status {bid.status}"})
    if not _bid_expired(bid):
        return None
    return await _expired_bid_recovery_refusal(svc, bid)


def _retry_bid_terms(
    offer: Any, bid: Any, request_data: dict[str, Any]
) -> tuple[Decimal, str, dict[str, Any], JSONResponse | None]:
    """Build chain-create terms from persisted bid/offer state, never client terms."""
    lock_material, lock_state = lock_material_state(request_data)
    if lock_state == "incomplete":
        return (
            Decimal(0),
            "",
            {},
            JSONResponse(
                status_code=400,
                content={
                    "error": "incomplete escrow lock material: the chain accepts either a lock_tx object of type "
                    "ESCROW_LOCK, or lock_signature together with integer lock_nonce (and optional integer lock_fee)"
                },
            ),
        )
    if lock_state != "complete":
        return (
            Decimal(0),
            "",
            {},
            JSONResponse(
                status_code=400,
                content={
                    "error": "escrow lock material is required: provide lock_tx or lock_signature with integer lock_nonce"
                },
            ),
        )
    amount = bid.price if isinstance(bid.price, Decimal) else Decimal(str(bid.price or 0))
    if not amount.is_finite() or amount <= 0:
        return Decimal(0), "", {}, JSONResponse(status_code=400, content={"error": "bid has no positive escrow amount"})
    return amount, offer.provider or bid.provider, lock_material, None


async def _create_bid_escrow_retry_result(
    svc: MarketService,
    bid: Any,
    provider: str,
    amount: Decimal,
    lock_material: dict[str, Any],
) -> dict[str, Any]:
    """Attempt the chain create and persist/return its retry outcome."""
    ok, detail = await _create_escrow(bid.id, bid.buyer, provider, amount, lock_material)
    status = BID_ESCROW_CREATED if ok else BID_ESCROW_LOCK_FAILED
    await svc.record_bid_escrow_outcome(
        bid.id,
        status,
        contract_id=detail if ok else None,
        error=None if ok else detail,
    )
    result: dict[str, Any] = {
        "bid_id": bid.id,
        "bid_status": bid.status,
        "escrow_status": status,
        "escrow_contract_id": detail if ok else None,
    }
    if not ok:
        result["escrow_error"] = detail
    return result


@router.post("/v1/market/bids/{bid_id}/escrow/retry", dependencies=[Depends(require_market_api_key)])
async def retry_bid_escrow(
    bid_id: str,
    request_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Retry escrow creation for a booking with buyer-signed lock material (#4553).

    The retry uses the persisted bid/offer terms, never caller-supplied
    provider/amount fields. It is the recovery path for both a booking made
    without lock material and a synchronous create that failed or timed out;
    the chain create itself is idempotent when the first lock already landed.
    """
    key, attempt, early = await _begin_operation(request, "retry_bid_escrow", {"bid_id": bid_id, "body": request_data})
    if early is not None:
        return early
    try:
        route = f"/v1/market/bids/{bid_id}/escrow/retry"
        is_operator, signer, gate_error = await _party_signature_precheck(request, request_data, route, action="escrow retry")
        if gate_error is not None:
            return await _reject_operation(key, attempt, gate_error)
        bid, actor_error = await _retry_bid_actor_error(svc, bid_id, is_operator=is_operator, signer=signer)
        if actor_error is not None:
            return await _reject_operation(key, attempt, actor_error)
        if bid is None:
            raise RuntimeError("bid missing after retry actor validation")
        state_error = await _retry_bid_state_error(svc, bid)
        if state_error is not None:
            return await _reject_operation(key, attempt, state_error)
        offer = await svc.get_offer(bid.offer_id)
        if offer is None:
            return await _reject_operation(
                key, attempt, JSONResponse(status_code=400, content={"error": "bid offer is missing"})
            )
        amount, provider, lock_material, terms_error = _retry_bid_terms(offer, bid, request_data)
        if terms_error is not None:
            return await _reject_operation(key, attempt, terms_error)
        result = await _create_bid_escrow_retry_result(svc, bid, provider, amount, lock_material)
        if key:
            await _get_operations_ledger().complete_async(key, attempt, jsonable_encoder(result))
        return result
    except Exception as e:
        logger.error("Error in POST /v1/market/bids/%s/escrow/retry: %s: %s", bid_id, type(e).__name__, str(e))
        await _fail_operation(key, attempt, type(e).__name__)
        raise


@router.post("/v1/market/bids/{bid_id}/complete", dependencies=[Depends(require_market_api_key)])
async def complete_bid(
    bid_id: str,
    request_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Complete a market bid after on-chain payment confirms.

    The confirmed payment tx must carry a payload reference binding it to
    this bid or its offer — ``bid_id``, ``offer_id``, ``order_id``, or
    ``job_id`` (the escrow convention keys ``payload.job_id`` to the bid
    id). A plain unbound transfer is refused (#1914). For an escrow-backed
    fixed-price booking the proof is a sealed settlement-signed
    ``ESCROW_RELEASE`` whose signed ``payload.billed`` gross equals the
    persisted bid price; the release leg's ``value`` is net of the chain
    escrow fee and is not the comparable amount (#4553)."""
    tx_hash = request_data.get("tx_hash") or request_data.get("transaction_hash", "")
    if not tx_hash:
        return JSONResponse(status_code=400, content={"error": "tx_hash is required"})
    key, attempt, early = await _begin_operation(request, "complete_bid", {"bid_id": bid_id, "body": request_data})
    if early is not None:
        return early
    try:
        result = await svc.complete_bid(bid_id, tx_hash)
        if key:
            await _get_operations_ledger().complete_async(key, attempt, jsonable_encoder(result))
        return result
    except ValueError as e:
        logger.info("Rejecting bid completion: %s", e)
        return await _reject_operation(key, attempt, JSONResponse(status_code=400, content={"error": str(e)}))
    except Exception as e:
        logger.error("Error in POST /v1/market/bids/%s/complete: %s: %s", bid_id, type(e).__name__, str(e))
        await _fail_operation(key, attempt, type(e).__name__)
        raise


class MatchRequest(BaseModel):
    """Request model for market matching (v0.6.6).

    #2612: non-operator callers must name a ``buyer_address`` and sign the
    request (``signer_address``/``issued_at``/``signature`` over the
    jobs-request message for route ``/v1/market/match`` with the binding
    below) — an anonymous user-tier call used to reserve the best offer
    for the full reservation TTL with no buyer identity at all. ``chain_id``
    doubles as the signature's chain field and the offer-chain filter.
    """

    requirements: dict[str, Any] = Field(default_factory=dict)
    max_price: Decimal | None = None
    preferred_region: str | None = None
    chain_id: str | None = None
    buyer_address: str | None = None
    signer_address: str | None = None
    issued_at: int | None = None
    signature: str | None = None

    @field_validator("max_price")
    @classmethod
    def _bounded_max_price(cls, v: Decimal | None) -> Decimal | None:
        # Same money ceiling as offer/booking/payment fields — a NaN or
        # unbounded max_price would otherwise reach the SQL price filter and
        # the coordinator task payload unchecked.
        if v is None:
            return v
        if not v.is_finite() or v < 0 or v > MAX_PAYMENT_AMOUNT:
            raise ValueError(f"max_price must be a finite amount between 0 and {MAX_PAYMENT_AMOUNT}")
        return v

    @model_validator(mode="after")
    def _valid_requirements(self) -> "MatchRequest":
        """#2619: requirements feed the match score and the coordinator
        payload — a non-numeric ``max_price``/``capacity`` used to 500
        *after* the offer was reserved and the task submitted. Reject them
        here, before any reservation side effect."""
        req = self.requirements or {}
        raw_max = req.get("max_price")
        if raw_max is not None:
            try:
                parsed = Decimal(str(raw_max))
            except InvalidOperation as exc:
                raise ValueError("requirements.max_price must be a finite number") from exc
            if not parsed.is_finite() or parsed < 0 or parsed > MAX_PAYMENT_AMOUNT:
                raise ValueError(f"requirements.max_price must be a finite amount between 0 and {MAX_PAYMENT_AMOUNT}")
        raw_cap = req.get("capacity")
        if raw_cap is not None:
            try:
                cap = Decimal(str(raw_cap))
            except InvalidOperation as exc:
                raise ValueError("requirements.capacity must be a finite number") from exc
            if not cap.is_finite() or cap <= 0:
                raise ValueError("requirements.capacity must be a positive finite number")
        return self


def _match_signature_binding(request: MatchRequest, buyer: str) -> dict[str, Any]:
    """Canonical binding a buyer signs for ``POST /v1/market/match`` (#2612).

    Covers the buyer identity plus every match input, so a captured
    signature cannot be re-aimed at different requirements or another
    buyer within its clock window.
    """
    return {
        "buyer_address": buyer,
        "requirements": request.requirements,
        "max_price": str(request.max_price) if request.max_price is not None else None,
        "preferred_region": request.preferred_region,
        "chain_id": request.chain_id,
    }


def _match_buyer_gate(http_request: Request, request: MatchRequest) -> JSONResponse | None:
    """#2612: a match reserves real offer inventory — bind it to a buyer.

    The operator credential bypasses; everyone else needs ``buyer_address``
    plus a fresh signature recovering to that address. Returns a ready
    error response, or None when the request may proceed.
    """
    if _is_operator(http_request):
        return None
    buyer = _canonical_or_none(request.buyer_address)
    if buyer is None:
        return JSONResponse(
            status_code=403,
            content={"error": "match requires buyer_address and a buyer wallet signature (or the operator credential)"},
        )
    error, signer = verify_jobs_request_signature(
        signer_address=request.signer_address,
        chain_id=request.chain_id,
        issued_at=request.issued_at,
        route="/v1/market/match",
        signature=request.signature,
        expected_chain_id=settings.default_chain_id or resolve_chain_id(),
        binding=_match_signature_binding(request, buyer),
    )
    if error or not signer:
        return JSONResponse(status_code=403, content={"error": error or "invalid match signature"})
    if canonical_address(signer) != buyer:
        return JSONResponse(status_code=403, content={"error": "match signature does not match buyer_address"})
    return None


@router.post("/v1/market/match", dependencies=[Depends(require_market_api_key)])
async def match_request(
    request: MatchRequest, http_request: Request, svc: Annotated[MatchingService, Depends(get_matching_service)]
) -> Any:
    """Match a compute request to the best available GPU offer (v0.6.6).

    Uses price-time priority matching and integrates with the agent-coordinator
    task queue. Reserves the matched offer via OfferFSM.

    Ledgered like the other mutating routes: the reservation commits before
    the coordinator task is submitted, so a retry cannot tell whether the
    first attempt reserved an offer (and possibly already queued the job).
    ``allow_adopt=False`` -- a replayed match would reserve a second offer,
    so ambiguous outcomes go ``uncertain`` and 409 until reconciled rather
    than silently double-reserving.
    """
    key, attempt, early = await _begin_operation(
        http_request, "match_request", request.model_dump(mode="python"), allow_adopt=False
    )
    if early is not None:
        return early
    buyer_gate = _match_buyer_gate(http_request, request)
    if buyer_gate is not None:
        return await _reject_operation(key, attempt, buyer_gate)
    try:
        logger.info("POST /v1/market/match called (chain_id=%s)", request.chain_id)
        match = await svc.match_and_assign(
            request.requirements,
            max_price=request.max_price,
            preferred_region=request.preferred_region,
            chain_id=request.chain_id,
            buyer_address=_canonical_or_none(request.buyer_address),
            reservation_ttl_seconds=match_reservation_ttl_seconds(),
        )
        result = {"status": "success", "match": match}
        if key:
            await _get_operations_ledger().complete_async(key, attempt, result)
        return result
    except ValueError as e:
        # #2619: invalid requirements are a client error — and they are
        # validated before any reservation, so nothing was claimed.
        logger.info("Rejecting match request: %s", e)
        return await _reject_operation(key, attempt, JSONResponse(status_code=400, content={"error": str(e)}))
    except Exception as e:
        logger.error("Error in POST /v1/market/match: %s: %s", type(e).__name__, str(e))
        await _fail_operation(key, attempt, type(e).__name__)
        raise


async def _offer_create_gate(request: Request, offer_data: dict[str, Any], svc: MarketService) -> JSONResponse | None:
    """#2611: a hardware offer names the provider that will be paid — prove it.

    Non-operator callers sign the jobs-request message for route
    ``/v1/market/offers`` with a binding covering the offer id, the claimed
    provider and ``offer_body_hash`` of the request body, and the recovered
    signer must equal that provider. A caller-supplied ``id`` that already
    exists replays only for the row's own provider (or the operator) —
    previously any key holder got the other provider's whole row back.
    Returns a ready error response, or None when the request may proceed.
    """
    if _is_operator(request):
        return None
    provider = _canonical_or_none(offer_data.get("provider"))
    if provider is None:
        return JSONResponse(
            status_code=403,
            content={"error": "offer creation requires a provider address and a provider wallet signature"},
        )
    offer_id = offer_data.get("id")
    binding = {
        "offer_id": str(offer_id or ""),
        "provider": provider,
        "offer_hash": offer_body_hash(offer_data),
    }
    error, signer = verify_jobs_request_signature(
        signer_address=offer_data.get("signer_address"),
        chain_id=offer_data.get("chain_id"),
        issued_at=offer_data.get("issued_at"),
        route="/v1/market/offers",
        signature=offer_data.get("signature"),
        expected_chain_id=settings.default_chain_id or resolve_chain_id(),
        binding=binding,
    )
    if error or not signer:
        return JSONResponse(status_code=403, content={"error": error or "invalid offer signature"})
    if canonical_address(signer) != provider:
        return JSONResponse(status_code=403, content={"error": "offer signature does not match provider"})
    if offer_id:
        existing = await svc.get_offer(str(offer_id))
        if existing is not None:
            existing_provider = _canonical_or_none(getattr(existing, "provider", None))
            if existing_provider != provider:
                return JSONResponse(
                    status_code=403,
                    content={"error": f"offer {offer_id} belongs to provider {existing_provider}"},
                )
    return None


@router.post("/v1/market/offers", dependencies=[Depends(require_market_api_key)])
async def create_offer(
    offer_data: dict[str, Any], request: Request, svc: Annotated[MarketService, Depends(get_market_service)]
) -> Any:
    """Create a new market offer"""
    key = ""
    attempt = 0
    try:
        logger.info("POST /v1/market/offers called with data keys: %s", offer_data.keys())
        if "provider" not in offer_data:
            if "wallet" in offer_data:
                offer_data["provider"] = offer_data["wallet"]
            elif "metadata" in offer_data and "provider" in offer_data.get("metadata", {}):
                offer_data["provider"] = offer_data["metadata"]["provider"]
            else:
                offer_data["provider"] = "default-provider"
        offer_gate = await _offer_create_gate(request, offer_data, svc)
        if offer_gate is not None:
            return offer_gate
        # Ephemeral proof fields are not offer columns (chain_id stays — it
        # is a real MarketOffer field and doubles as the signature chain).
        for ephemeral in ("signer_address", "issued_at", "signature"):
            offer_data.pop(ephemeral, None)
        # Re-executing a crashed create would mint a second offer id, so this
        # op is non-adoptable: an expired lease goes ``uncertain`` for operator
        # resolution instead of risking a duplicate.
        key, attempt, early = await _begin_operation(request, "create_offer", offer_data, allow_adopt=False)
        if early is not None:
            return early
        result = await svc.create_offer(offer_data)
        logger.info("POST /v1/market/offers created offer with id: %s", result.id)
        # to_jsonable keeps Decimal prices exact — the raw model would be
        # float-cast by jsonable_encoder (#1635). The ledger stores the same
        # encoding so replay matches the live response.
        response_body = to_jsonable(result.model_dump(mode="python"))
        if key:
            await _get_operations_ledger().complete_async(key, attempt, response_body)
        return response_body
    except ValueError as e:
        # Only reachable from the status validation the service now does: a request naming a
        # state this service does not have. 400 rather than the 500 that splatting the body
        # into the model produced for every other kind of bad field (V23-83).
        logger.info("Rejecting offer creation: %s", e)
        return await _reject_operation(key, attempt, JSONResponse(status_code=400, content={"error": str(e)}))
    except Exception as e:
        logger.error("Error in POST /v1/market/offers: %s: %s", type(e).__name__, str(e))
        # create_offer may have committed before raising — terminal so a
        # retry cannot mint a duplicate offer.
        await _fail_operation(key, attempt, type(e).__name__, terminal=True)
        raise


@router.get("/v1/market/analytics")
async def get_analytics(
    svc: Annotated[MarketService, Depends(get_market_service)],
    # `period_type: str | None` with no default is a *required* query parameter to FastAPI --
    # the same accident V23-83 found on cancel_offer and v0.6.6 found on /offers. The service
    # below has always declared `period_type: str = "daily"`, and that default was unreachable:
    # a caller who omitted the parameter got 422 instead, and one who supplied it overrode it.
    # Stating "daily" here restores the intended behaviour and puts the default in the spec.
    period_type: str = "daily",
) -> Any:
    """Get market analytics"""
    return await svc.get_analytics(period_type=period_type)


@router.get("/v1/market")
async def get_market_overview(svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Get hardware+software bundle market overview"""
    logger.info("GET /v1/market called - market overview")
    offers = await svc.list_offers()
    # By state, not by spelling: one of the four offers in the deployed database is stored as
    # "open", so it was counted in `total_offers` and left out of `active_offers`, and left out
    # of the regions and service types the overview advertises -- an offer that is available
    # and invisible (V23-83).
    active_offers = [o for o in offers if try_to_offer_status(str(o.get("status", ""))) is OfferStatus.AVAILABLE]
    avg_price = Decimal("0")
    if active_offers:
        # `.get("price_per_hour", 0)` returns the default only when the key is missing, and it
        # never is -- `list_offers` puts it in every dict. `price_per_hour` is nullable and
        # defaults to None, so one priceless offer made this `int + None` and the whole
        # overview answered 500. Not reachable before: `active_offers` was only ever empty in
        # the tests, and every offer in the deployed database happens to carry a price
        # (V23-83).
        # Via `str` because these dicts are untyped: a price that arrived as a float would
        # otherwise raise on `Decimal + float` rather than quietly rounding.
        prices = [Decimal(str(o.get("price_per_hour") or 0)) for o in active_offers]
        avg_price = sum(prices, Decimal("0")) / len(active_offers)
    return {
        "status": "operational",
        "total_offers": len(offers),
        "active_offers": len(active_offers),
        "average_price_per_hour": str(avg_price),
        "regions": list({o.get("region", "unknown") for o in active_offers}),
        "service_types": list({o.get("service_type", "unknown") for o in active_offers}),
        "timestamp": svc.get_current_timestamp(),
    }


@router.get("/v1/market/offers/{offer_id}/history")
async def get_offer_history(offer_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Get offer history (migrated from Coordinator API)"""
    logger.info("GET /v1/market/offers/%s/history called", offer_id)
    offer = await svc.get_offer(offer_id)
    if not offer:
        return JSONResponse(status_code=404, content={"error": "Offer not found"})
    # #2624: figures computed from the offer's bids — no more fixed zeros.
    return await svc.get_offer_history(offer)


@router.post("/v1/market/offers/{offer_id}/cancel", dependencies=[Depends(require_market_api_key)])
async def cancel_offer(
    offer_id: str,
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    # `reason: str | None` with no default is a *required* query parameter to FastAPI, and the
    # published spec said so. Cancelling without one answered 422 -- so the 500 underneath was
    # only reachable by a caller who happened to send `?reason=`, which is why this endpoint
    # looked merely awkward rather than broken. The body already defaults it (V23-83).
    reason: str | None = None,
    cancel_data: dict[str, Any] | None = None,
) -> Any:
    """Cancel offer (migrated from Coordinator API)"""
    logger.info("POST /v1/market/offers/%s/cancel called", offer_id)
    key, attempt, early = await _begin_operation(request, "cancel_offer", {"offer_id": offer_id, "reason": reason})
    if early is not None:
        return early
    # #1893 respin: signature precheck runs BEFORE the offer lookup so
    # unsigned/badly-signed callers get 403 without learning whether the
    # offer exists; the signer↔provider match still happens post-lookup.
    is_operator, signer, gate_error = await _party_signature_precheck(
        request,
        cancel_data or {},
        f"/v1/market/offers/{offer_id}/cancel",
        action="offer cancel",
    )
    if gate_error is not None:
        return await _reject_operation(key, attempt, gate_error)
    offer = await svc.get_offer(offer_id)
    if not offer:
        return await _reject_operation(key, attempt, JSONResponse(status_code=404, content={"error": "Offer not found"}))
    provider_canonical = _canonical_or_none(getattr(offer, "provider", None))
    if not is_operator and (signer is None or provider_canonical is None or signer != provider_canonical):
        return await _reject_operation(
            key, attempt, JSONResponse(status_code=403, content={"error": "signer is not a party to this object"})
        )

    current = try_to_offer_status(offer.status)
    if current is OfferStatus.DELISTED:
        # Compared by state: "closed" and "delisted" are this end state too, and an offer
        # stored under either used to fall through to the transition and be told the
        # transition was invalid, rather than that it was already cancelled.
        return await _reject_operation(
            key, attempt, JSONResponse(status_code=400, content={"error": "Offer already cancelled"})
        )
    if current is None:
        return await _reject_operation(
            key, attempt, JSONResponse(status_code=400, content={"error": f"Offer has an unknown status: '{offer.status}'"})
        )
    if current in (OfferStatus.RESERVED, OfferStatus.IN_USE):
        # A buyer holds this offer (reserved) or is running paid work on it
        # (in_use/escrowed). Cancelling must not silently release the hold or
        # delist out from under the job — the stranded-reservation recovery
        # path (#816) did exactly that and is replaced by an explicit refusal;
        # the hold is released by the booking/bid lifecycle, not by cancel.
        logger.info("Refusing to cancel offer %s in status %s", offer_id, offer.status)
        return await _reject_operation(
            key,
            attempt,
            JSONResponse(status_code=400, content={"error": f"Offer cannot be cancelled while it is {offer.status}"}),
        )
    try:
        await svc.update_offer_status(offer_id, "cancelled")
    except ValueError:
        # Reached for an offer someone holds: RESERVED can go to IN_USE, back to AVAILABLE, or
        # EXPIRED, but not straight to DELISTED -- a provider cannot delist out from under a
        # buyer who has reserved. 400 rather than 409 to match `book_offer` over this same
        # resource, where 409 is reserved for optimistic-concurrency mismatches (V23-81).
        logger.info("Refusing to cancel offer %s in status %s", offer_id, offer.status)
        return await _reject_operation(
            key,
            attempt,
            JSONResponse(status_code=400, content={"error": f"Offer cannot be cancelled while it is {offer.status}"}),
        )
    cancelled_offer = {
        "offer_id": offer_id,
        "status": "cancelled",
        "cancelled_at": svc.get_current_timestamp(),
        "reason": reason or "user_requested",
    }
    if key:
        await _get_operations_ledger().complete_async(key, attempt, cancelled_offer)
    logger.info("Cancelled offer %s", offer_id)
    return cancelled_offer


@router.get("/v1/market/performance")
async def get_market_performance(
    svc: Annotated[MarketService, Depends(get_market_service)],
    # Required by the same accident as /analytics above, and feeding the same service default.
    period: str = "daily",
) -> Any:
    """Get market performance metrics (migrated from Coordinator API)"""
    logger.info("GET /v1/market/performance called with period=%s", period)
    # #2624: computed from bids/offers — the previous body returned the
    # analytics defaults (all zero) for every performance field.
    return await svc.get_market_performance(period)


@router.post("/v1/market/dynamic-pricing", dependencies=[Depends(require_market_api_key)])
async def calculate_dynamic_pricing(
    offer_id: str,
    current_demand: int,
    current_supply: int,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Calculate dynamic pricing based on supply/demand (migrated from Coordinator API)"""
    logger.info("POST /v1/market/dynamic-pricing called for offer %s", offer_id)
    offer = await svc.get_offer(offer_id)
    if not offer:
        return JSONResponse(status_code=404, content={"error": "Offer not found"})
    base_price = offer.price_per_hour or 0
    supply_demand_ratio = current_demand / max(current_supply, 1)
    if supply_demand_ratio > 1.5:
        price_multiplier = 1.2
    elif supply_demand_ratio > 1.0:
        price_multiplier = 1.1
    elif supply_demand_ratio < 0.5:
        price_multiplier = 0.9
    else:
        price_multiplier = 1.0
    suggested_price = base_price * Decimal(str(price_multiplier))
    return {
        "offer_id": offer_id,
        # str(Decimal): price fields must not be float-cast by
        # jsonable_encoder (#1635).
        "base_price": str(base_price) if base_price else "0",
        "suggested_price": str(suggested_price),
        "price_multiplier": price_multiplier,
        "supply_demand_ratio": supply_demand_ratio,
        "current_demand": current_demand,
        "current_supply": current_supply,
        "reason": "dynamic_pricing_calculation",
    }
