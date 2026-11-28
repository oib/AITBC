"""Migrated exchange payment endpoints (compatibility layer)."""

import asyncio
import time
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aitbc import exchange_payment
from aitbc.aitbc_logging import get_logger
from aitbc_agent_core import get_active_brand

from ..config import settings
from ..dependencies import get_session_dep, require_trading_api_key, require_webhook_signature
from ..domain import ExchangePayment
from ..services.trading_service import MAX_MONEY_AMOUNT
from ..storage import get_session

router = APIRouter(tags=["exchange"])
logger = get_logger(__name__)

_brand = get_active_brand()

# Peg/fee/timeout config is single-sourced in aitbc.exchange_payment (#3051)
# — this dict only carries the trading-local fields.
ETHEREUM_CONFIG: dict[str, Any] = {
    "testnet": True,
    "main_address": "0x0000000000000000000000000000000000000000",
    "exchange_rate": exchange_payment.EXCHANGE_RATE_ETH_TO_AITBC,
    "min_confirmations": exchange_payment.EXCHANGE_MIN_CONFIRMATIONS,
    "payment_timeout": exchange_payment.EXCHANGE_PAYMENT_TIMEOUT_SECONDS,
}

_ZERO_ADDRESS = "0x" + "0" * 40


def _deposit_address() -> str:
    """Configured treasury address, or "" when the deposit flow is not set up.

    Same contract as the coordinator-api copy (#2709): unset, blank, or the
    zero address all mean "not configured" — create-payment must refuse
    rather than hand a client a burn address.
    """
    address = (settings.exchange_deposit_address or "").strip()
    if not address or address.lower() == _ZERO_ADDRESS:
        return ""
    return address


def _require_deposit_address() -> str:
    """Deposit address or 501 — #2709 contract, applied to this copy (#3284).

    No configured treasury address means refuse: never write a pending row
    pointing at a burn/placeholder address.
    """
    address = _deposit_address()
    if not address:
        raise HTTPException(status_code=501, detail="Exchange deposits are not configured on this node")
    return address


class ExchangePaymentRequest(BaseModel):
    """Exchange payment request schema."""

    user_id: str
    aitbc_amount: Decimal
    eth_amount: Decimal


def _payment_dict(payment: ExchangePayment) -> dict[str, Any]:
    """Serialize an ``ExchangePayment`` to the historical response shape."""
    return {
        "payment_id": payment.payment_id,
        "user_id": payment.user_id,
        "aitbc_amount": str(payment.aitbc_amount),
        "eth_amount": str(payment.eth_amount),
        "payment_address": payment.payment_address,
        "status": payment.status,
        "created_at": payment.created_at,
        "expires_at": payment.expires_at,
        "confirmations": payment.confirmations,
        "tx_hash": payment.tx_hash,
    }


async def _replayed_payment(session: AsyncSession, idempotency_key: str, user_id: str) -> dict[str, Any] | None:
    """Stored payment for a replayed Idempotency-Key; None when absent.

    A key claimed by another account is a 409, matching both the pre-check
    and the lost-race replay (#2844).
    """
    existing = await session.scalar(select(ExchangePayment).where(ExchangePayment.idempotency_key == idempotency_key))
    if existing is None:
        return None
    if existing.user_id != user_id:
        raise HTTPException(status_code=409, detail="Idempotency-Key already used by another account")
    return _payment_dict(existing)


@router.post("/v1/exchange/create-payment", dependencies=[Depends(require_trading_api_key)])
async def create_exchange_payment(
    payment_request: ExchangePaymentRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
) -> dict[str, Any]:
    """Create a new Ethereum payment request (migrated from Coordinator API).

    Supports idempotency via the ``Idempotency-Key`` header: if the same key
    is replayed, the original payment is returned instead of creating a duplicate.
    """
    # #1608: Decimal("NaN")/"Infinity" parse fine but explode on comparison —
    # reject non-finite amounts before any arithmetic.
    if not payment_request.aitbc_amount.is_finite() or not payment_request.eth_amount.is_finite():
        raise HTTPException(status_code=400, detail="Amounts must be finite")
    if payment_request.aitbc_amount <= 0 or payment_request.eth_amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid amount")
    # #1727: finite+positive is not enough — cap at the shared money ceiling
    # (market MAX_PAYMENT_AMOUNT / exchange _MARKET_MAX_PRICE) so a fuzzed
    # 1e30 magnitude cannot be booked.
    if payment_request.aitbc_amount > MAX_MONEY_AMOUNT or payment_request.eth_amount > MAX_MONEY_AMOUNT:
        raise HTTPException(status_code=400, detail=f"Amount must not exceed {MAX_MONEY_AMOUNT}")
    # Same peg + client tolerance as the coordinator-api copy (#3051).
    if not exchange_payment.eth_amount_matches(payment_request.aitbc_amount, payment_request.eth_amount):
        raise HTTPException(status_code=400, detail="Amount mismatch")

    deposit_address = _require_deposit_address()

    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key:
        replay = await _replayed_payment(session, idempotency_key, payment_request.user_id)
        if replay is not None:
            return replay

    now = int(time.time())
    payment = ExchangePayment(
        user_id=payment_request.user_id,
        aitbc_amount=payment_request.aitbc_amount,
        eth_amount=payment_request.eth_amount,
        payment_address=deposit_address,
        status="pending",
        idempotency_key=idempotency_key,
        created_at=now,
        expires_at=now + ETHEREUM_CONFIG["payment_timeout"],
        confirmations=0,
    )
    session.add(payment)
    try:
        await session.commit()
    except IntegrityError:
        # #2844: lost the check-then-insert race on idempotency_key — replay
        # the winner's row instead of surfacing a 500.
        await session.rollback()
        if idempotency_key:
            replay = await _replayed_payment(session, idempotency_key, payment_request.user_id)
            if replay is not None:
                return replay
        raise
    await session.refresh(payment)
    logger.info("Created exchange payment %s for user %s", payment.payment_id, payment.user_id)
    background_tasks.add_task(_monitor_payment, payment.payment_id)
    return _payment_dict(payment)


@router.get("/v1/exchange/payment-status/{payment_id}", dependencies=[Depends(require_trading_api_key)])
async def get_exchange_payment_status(
    payment_id: str,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
) -> dict[str, Any]:
    """Get payment status (migrated from Coordinator API)."""
    payment = await session.get(ExchangePayment, payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    if payment.status == "pending" and time.time() > payment.expires_at:
        payment.status = "expired"
        session.add(payment)
        await session.commit()
        await session.refresh(payment)
    return _payment_dict(payment)


@router.post("/v1/exchange/confirm-payment/{payment_id}", dependencies=[Depends(require_webhook_signature)])
def confirm_exchange_payment(
    payment_id: str,
    tx_hash: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session_dep)],
) -> dict[str, Any]:
    """Confirm payment (webhook from payment processor, migrated from Coordinator API).

    Disabled until real on-chain transaction verification and minting are
    implemented — the migrated code accepted any caller-supplied tx_hash
    behind only an HMAC check and "minted" via a log line, i.e. free
    confirmation of unpaid deposits (#1410). Same contract as
    coordinator-api's exchange router, which returns 501 here.
    """
    raise HTTPException(
        status_code=501,
        detail="Payment confirmation is disabled until on-chain transaction verification is implemented",
    )


@router.get("/v1/exchange/rates", dependencies=[Depends(require_trading_api_key)])
def get_exchange_rates() -> dict[str, Any]:
    """Get current exchange rates (migrated from Coordinator API).

    ``fee_percent`` reports the shared ``EXCHANGE_FEE_PCT`` config via
    ``aitbc.exchange_payment.exchange_fee_percent`` — identical to the
    coordinator-api copy (#3051).
    """
    return {
        "eth_to_aitbc": exchange_payment.EXCHANGE_RATE_ETH_TO_AITBC,
        "aitbc_to_eth": Decimal("1") / exchange_payment.EXCHANGE_RATE_ETH_TO_AITBC,
        "fee_percent": exchange_payment.exchange_fee_percent(),
    }


@router.get("/v1/exchange/market-stats", dependencies=[Depends(require_trading_api_key)])
async def get_market_stats(session: Annotated[AsyncSession, Depends(get_session_dep)]) -> dict[str, Any]:
    """Get market statistics (migrated from Coordinator API)."""
    yesterday_time = int(time.time()) - 24 * 60 * 60
    volume_result = await session.execute(
        select(func.coalesce(func.sum(ExchangePayment.aitbc_amount), 0)).where(
            ExchangePayment.status == "confirmed",
            ExchangePayment.confirmed_at > yesterday_time,
        )
    )
    daily_volume = Decimal(volume_result.scalar_one())
    base_price = Decimal("1") / exchange_payment.EXCHANGE_RATE_ETH_TO_AITBC
    # Configured peg, not a traded price — honest 24h change is 0 until a real rate feed exists.
    price_change_percent = Decimal("0")
    total_result = await session.execute(
        select(func.count()).select_from(ExchangePayment).where(ExchangePayment.status == "confirmed")
    )
    pending_result = await session.execute(
        select(func.count()).select_from(ExchangePayment).where(ExchangePayment.status == "pending")
    )
    return {
        "price": str(base_price),
        "price_change_24h": price_change_percent,
        "daily_volume": str(daily_volume),
        "daily_volume_eth": str(daily_volume / exchange_payment.EXCHANGE_RATE_ETH_TO_AITBC),
        "total_payments": total_result.scalar_one(),
        "pending_payments": pending_result.scalar_one(),
    }


@router.get("/v1/exchange/wallet/balance", dependencies=[Depends(require_trading_api_key)])
def get_exchange_wallet_balance() -> dict[str, Any]:
    """Get Ethereum wallet balance (migrated from Coordinator API)."""
    return {
        "balance": 0.0,
        "unconfirmed_balance": 0.0,
        "address": ETHEREUM_CONFIG["main_address"],
    }  # not-money: stub/demo response, not a live amount


@router.get("/v1/exchange/wallet/info", dependencies=[Depends(require_trading_api_key)])
def get_exchange_wallet_info() -> dict[str, Any]:
    """Get comprehensive wallet information (migrated from Coordinator API)."""
    return {
        "address": ETHEREUM_CONFIG["main_address"],
        "network": "testnet",
        "balance": 0.0,
        "transactions": [],
    }  # not-money: stub/demo response, not a live amount


async def _monitor_payment(payment_id: str) -> None:
    """Monitor payment for confirmation (background task, migrated from Coordinator API).

    #3285: a fresh session per poll — holding one AsyncSession across the
    sleep pinned a pooled connection for up to EXCHANGE_PAYMENT_TIMEOUT_SECONDS
    (1h), so ~15 create-payment calls exhausted the pool and 500'd every
    DB-backed route. Per-iteration sessions also drop the identity-map cache,
    so a status change made elsewhere is actually observed.
    """
    while True:
        async with get_session() as session:
            payment = await session.get(ExchangePayment, payment_id)
            if payment is None:
                return
            if payment.status == "pending" and time.time() > payment.expires_at:
                payment.status = "expired"
                session.add(payment)
                await session.commit()
                logger.info("Payment %s expired", payment_id)
                return
            if payment.status != "pending":
                return
        await asyncio.sleep(30)
