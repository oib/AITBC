"""
Trading service for managing trading operations
"""

import math
import os
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from ..domain.base import utcnow_naive as _utcnow
from ..domain.trading import (
    NegotiationStatus,
    SettlementType,
    TradeAgreement,
    TradeMatch,
    TradeNegotiation,
    TradeRequest,
    TradeSettlement,
    TradeStatus,
    TradeType,
)

_DEFAULT_SETTLEMENT_TTL_SECONDS = 7 * 24 * 3600

# #1727: shared money ceiling — the same 1e15 bound the market service's
# MAX_PAYMENT_AMOUNT, the exchange _MARKET_MAX_PRICE/_ENV_DECIMAL_MAX and
# subscriptions._MAX_PRICE_FILTER use. A finite-but-absurd magnitude (1e30)
# has no sane interpretation and overflows Numeric(20,8) on stricter backends.
MAX_MONEY_AMOUNT = Decimal("1000000000000000")


def _settlement_ttl() -> timedelta:
    """Settlement lifetime before a stuck SETTLING row is failed (#1554)."""
    try:
        seconds = int(os.environ.get("TRADE_SETTLEMENT_TTL_SECONDS", str(_DEFAULT_SETTLEMENT_TTL_SECONDS)))
    except (TypeError, ValueError):
        seconds = _DEFAULT_SETTLEMENT_TTL_SECONDS
    return timedelta(seconds=max(60, seconds))


# #1756: the business ids (request_id/match_id/agreement_id/settlement_id)
# are deliberately NOT stripped — they are the caller-visible natural keys
# the UNIQUE constraints dedup on, so a client retry can replay instead of
# stacking a duplicate. ``id`` and the lifecycle/counter columns stay
# server-owned.
_REQUEST_SERVER_FIELDS = frozenset(
    {
        "id",
        "status",
        "match_count",
        "negotiation_count",
        "best_match_score",
        "created_at",
        "updated_at",
        "last_activity",
    }
)

_MATCH_SERVER_FIELDS = frozenset(
    {
        "id",
        "status",
        "created_at",
        "updated_at",
        "last_interaction",
    }
)

_AGREEMENT_SERVER_FIELDS = frozenset(
    {
        "id",
        "status",
        "execution_status",
        "completion_percentage",
        "created_at",
        "updated_at",
        "signed_at",
        "starts_at",
        "ends_at",
        "completed_at",
    }
)

_SETTLEMENT_SERVER_FIELDS = frozenset(
    {
        "id",
        "status",
        "initiated_at",
        "processed_at",
        "completed_at",
        "refunded_at",
        "payment_status",
        "transaction_id",
        "transaction_hash",
        "block_number",
        "dispute_raised",
        "expires_at",
    }
)

_NEGOTIATION_SERVER_FIELDS = frozenset(
    {
        "id",
        "status",
        "negotiation_round",
        "concession_count",
        "counter_offer_count",
        "agreement_score",
        "created_at",
        "updated_at",
        "started_at",
        "completed_at",
        "expires_at",
        "last_offer_at",
        "negotiation_history",
        "ai_recommendations",
    }
)

# #1562/#1608: legacy P2P rows carried expires_at columns with zero readers.
# The sweep runs lazily on every legacy read path (and once per /v1/transactions
# fetch) — there is no background sweeper in this service. Rows predating the
# TTL fallback (NULL expires_at) use created_at + TTL, matching the
# InterChainTrade lazy-expiry pattern.
_DEFAULT_LEGACY_TTL_SECONDS = 7 * 24 * 3600
_LEGACY_EXPIRABLE_REQUEST_STATUSES = {TradeStatus.OPEN, TradeStatus.MATCHING, TradeStatus.NEGOTIATING}
_LEGACY_EXPIRABLE_MATCH_STATUSES = {TradeStatus.OPEN, TradeStatus.MATCHING, TradeStatus.NEGOTIATING}
_LEGACY_EXPIRABLE_NEGOTIATION_STATUSES = {
    NegotiationStatus.PENDING,
    NegotiationStatus.ACTIVE,
    NegotiationStatus.COUNTERED,
}


def _legacy_ttl() -> timedelta:
    try:
        seconds = int(os.environ.get("TRADING_LEGACY_TTL_SECONDS", str(_DEFAULT_LEGACY_TTL_SECONDS)))
    except (TypeError, ValueError):
        seconds = _DEFAULT_LEGACY_TTL_SECONDS
    return timedelta(seconds=max(60, seconds))


class LegacyCreateConflictError(Exception):
    """Caller-supplied natural id is taken by a row with a different payload (#1756)."""


_LEGACY_ID_MAX_LENGTH = 128
_MONEY_QUANTUM = Decimal("0.00000001")  # Numeric(20,8)


def _require_legacy_id(value: Any, field: str) -> str:
    """Validate a caller-supplied business id before it hits the UNIQUE column."""
    if not isinstance(value, str) or not value.strip() or len(value) > _LEGACY_ID_MAX_LENGTH:
        raise ValueError(f"{field} must be a non-empty string of at most {_LEGACY_ID_MAX_LENGTH} characters")
    return value


def _field_values_equal(stored: Any, candidate: Any) -> bool:
    """Compare a stored column value with the freshly-built candidate's.

    Retries must compare equal even where the round-trip changes the
    representation: datetimes come back tz-naive and Numeric(20,8) columns
    quantize Decimals, so both are normalized before ``==``.
    """
    if isinstance(stored, datetime) and isinstance(candidate, datetime):
        return stored.replace(tzinfo=None) == candidate.replace(tzinfo=None)
    if isinstance(stored, Decimal) and isinstance(candidate, Decimal):
        if not (stored.is_finite() and candidate.is_finite()):
            return False
        return stored.quantize(_MONEY_QUANTUM) == candidate.quantize(_MONEY_QUANTUM)
    return bool(stored == candidate)


_RowT = TypeVar("_RowT")


def _model_or_value_error(model: type, data: dict[str, Any]):
    """Build a SQLModel row, mapping pydantic ValidationError to ValueError.

    The legacy routers accept arbitrary JSON dicts; without this the model's
    ValidationError escaped as an HTTP 500 instead of a client error (#1608).
    """
    try:
        return model(**data)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


def _require_str(data: dict[str, Any], key: str) -> None:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")


def _require_enum(data: dict[str, Any], key: str, enum: type) -> None:
    try:
        enum(data.get(key))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be one of {[member.value for member in enum]}") from exc


def _require_number(data: dict[str, Any], key: str, low: float, high: float) -> None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    if not low <= float(value) <= high:
        raise ValueError(f"{key} must be between {low} and {high}")


def _optional_decimal(data: dict[str, Any], key: str) -> None:
    if key not in data or data[key] is None:
        return
    try:
        value = Decimal(str(data[key]))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{key} must be a decimal") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"{key} must be a finite non-negative decimal")
    if value > MAX_MONEY_AMOUNT:
        raise ValueError(f"{key} must not exceed {MAX_MONEY_AMOUNT}")


def _validate_request_data(data: dict[str, Any]) -> None:
    _require_str(data, "buyer_agent_id")
    _require_enum(data, "trade_type", TradeType)
    _require_str(data, "title")
    priority = data.get("priority", 5)
    if isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 10:
        raise ValueError("priority must be an integer between 1 and 10")


def _validate_match_data(data: dict[str, Any]) -> None:
    for key in ("request_id", "buyer_agent_id", "seller_agent_id"):
        _require_str(data, key)
    _require_number(data, "match_score", 0, 100)
    _require_number(data, "confidence_level", 0, 1)
    for key in (
        "price_compatibility",
        "timing_compatibility",
        "specification_compatibility",
        "reputation_compatibility",
        "geographic_compatibility",
    ):
        _require_number(data, key, 0, 100)


def _validate_agreement_data(data: dict[str, Any]) -> None:
    for key in ("negotiation_id", "buyer_agent_id", "seller_agent_id", "title"):
        _require_str(data, key)
    _require_enum(data, "trade_type", TradeType)
    _require_enum(data, "settlement_type", SettlementType)
    _optional_decimal(data, "total_price")


def _validate_settlement_data(data: dict[str, Any]) -> None:
    for key in ("agreement_id", "buyer_agent_id", "seller_agent_id"):
        _require_str(data, key)
    _require_enum(data, "settlement_type", SettlementType)
    for key in ("total_amount", "platform_fee", "processing_fee", "gas_fee", "net_amount_seller"):
        _optional_decimal(data, key)


def _validate_negotiation_data(data: dict[str, Any]) -> None:
    _require_str(data, "match_id")


class TradingService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _find_legacy_by_id(self, model: type, id_field: str, value: str) -> Any | None:
        stmt = select(model).where(getattr(model, id_field) == value)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def _require_legacy_ref(self, model: type, id_field: str, value: str) -> Any:
        """#3287: the legacy FK chain (request→match→negotiation→agreement→
        settlement) was unenforced on SQLite — creates accepted orphans.
        Reject a dangling reference before insert; on PostgreSQL the same
        check turns the guaranteed FK IntegrityError into a clean 422."""
        row = await self._find_legacy_by_id(model, id_field, value)
        if row is None:
            raise ValueError(f"{id_field} '{value}' does not reference an existing row")
        return row

    @staticmethod
    def _legacy_order_by(model: type):
        """Deterministic ordering for offset-paginated legacy lists (#3287)."""
        return (col(model.created_at).desc(), col(model.id).desc())

    def _legacy_payload_snapshot(self, row: Any, data: dict[str, Any], id_field: str) -> dict[str, Any]:
        """Caller-supplied field values off the freshly built model.

        Only keys the caller actually sent are captured (server-owned fields
        like status/counters/timestamps legitimately drift after the first
        write, so a progressed row must still replay). Values are compared
        post-coercion — ``row`` is the new model instance, so enums,
        Decimals and datetimes are already normalized. Snapshotted up front
        because the row's attributes may be expired by the rollback in the
        IntegrityError replay path.
        """
        model_fields = type(row).model_fields
        return {key: getattr(row, key) for key in data if key != id_field and key in model_fields}

    @staticmethod
    def _legacy_payload_matches(existing: Any, snapshot: dict[str, Any]) -> bool:
        return all(_field_values_equal(getattr(existing, key), value) for key, value in snapshot.items())

    async def _insert_legacy(
        self, row: _RowT, model: type[_RowT], data: dict[str, Any], id_field: str, caller_id: Any
    ) -> _RowT:
        """Commit a legacy create with idempotent replay on the natural id (#1756).

        ``caller_id`` is the business id the caller supplied (None when the
        server minted one — minted ids cannot collide meaningfully, and a
        random collision still surfaces as IntegrityError). A retry
        presenting an existing id replays the stored row when the payload
        matches, and raises LegacyCreateConflictError (HTTP 409) when the
        same id names different terms.
        """
        snapshot = self._legacy_payload_snapshot(row, data, id_field)
        if caller_id is not None:
            caller_id = _require_legacy_id(caller_id, id_field)
            existing = await self._find_legacy_by_id(model, id_field, caller_id)
            if existing is not None:
                if self._legacy_payload_matches(existing, snapshot):
                    return existing
                raise LegacyCreateConflictError(f"{id_field} '{caller_id}' already exists with different terms")
        self.session.add(row)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            if caller_id is not None:
                # Lost the first-write race (or hit a different UNIQUE
                # column): re-read by the caller id — replay on match,
                # conflict on mismatch, otherwise re-raise the original.
                existing = await self._find_legacy_by_id(model, id_field, caller_id)
                if existing is not None:
                    if self._legacy_payload_matches(existing, snapshot):
                        return existing
                    raise LegacyCreateConflictError(f"{id_field} '{caller_id}' already exists with different terms") from None
            raise
        await self.session.refresh(row)
        return row

    async def expire_stale_legacy(self) -> None:
        """#1562: flip expired non-terminal legacy P2P rows on read paths.

        Requests/matches have no ``expired`` TradeStatus, so they land on
        ``cancelled``; negotiations use ``NegotiationStatus.EXPIRED``. NULL
        ``expires_at`` rows fall back to ``created_at + TRADING_LEGACY_TTL_SECONDS``.
        """
        now = _utcnow()
        cutoff = now - _legacy_ttl()
        expired_predicate = or_(
            TradeRequest.expires_at < now,  # type: ignore[operator]
            and_(  # type: ignore[operator]
                TradeRequest.expires_at.is_(None),  # type: ignore[union-attr]
                TradeRequest.created_at < cutoff,  # type: ignore[operator]
            ),
        )
        await self.session.execute(
            update(TradeRequest)
            .where(TradeRequest.status.in_(list(_LEGACY_EXPIRABLE_REQUEST_STATUSES)))  # type: ignore[attr-defined]
            .where(expired_predicate)
            .values(status=TradeStatus.CANCELLED, updated_at=now)
        )

        match_expired_predicate = or_(
            TradeMatch.expires_at < now,  # type: ignore[operator]
            and_(  # type: ignore[operator]
                TradeMatch.expires_at.is_(None),  # type: ignore[union-attr]
                TradeMatch.created_at < cutoff,  # type: ignore[operator]
            ),
        )
        await self.session.execute(
            update(TradeMatch)
            .where(TradeMatch.status.in_(list(_LEGACY_EXPIRABLE_MATCH_STATUSES)))  # type: ignore[attr-defined]
            .where(match_expired_predicate)
            .values(status=TradeStatus.CANCELLED, updated_at=now)
        )

        negotiation_expired_predicate = or_(
            TradeNegotiation.expires_at < now,  # type: ignore[operator]
            and_(  # type: ignore[operator]
                TradeNegotiation.expires_at.is_(None),  # type: ignore[union-attr]
                TradeNegotiation.created_at < cutoff,  # type: ignore[operator]
            ),
        )
        await self.session.execute(
            update(TradeNegotiation)
            .where(TradeNegotiation.status.in_(list(_LEGACY_EXPIRABLE_NEGOTIATION_STATUSES)))  # type: ignore[attr-defined]
            .where(negotiation_expired_predicate)
            .values(status=NegotiationStatus.EXPIRED, updated_at=now)
        )
        await self.session.commit()

    async def list_requests(
        self,
        status: str | None = None,
        buyer_agent_id: str | None = None,
        trade_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TradeRequest]:
        """List trade requests"""
        await self.expire_stale_legacy()
        stmt = select(TradeRequest)
        if status:
            stmt = stmt.where(TradeRequest.status == status)
        if buyer_agent_id:
            stmt = stmt.where(TradeRequest.buyer_agent_id == buyer_agent_id)
        if trade_type:
            stmt = stmt.where(TradeRequest.trade_type == trade_type)
        stmt = stmt.order_by(*self._legacy_order_by(TradeRequest))
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def get_request(self, request_id: str) -> TradeRequest | None:
        """Get a specific trade request"""
        await self.expire_stale_legacy()
        stmt = select(TradeRequest).where(TradeRequest.request_id == request_id)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def create_request(self, request_data: dict[str, Any]) -> TradeRequest:
        """Create a new trade request"""
        data = {k: v for k, v in request_data.items() if k not in _REQUEST_SERVER_FIELDS}
        caller_id = data.get("request_id")
        data.setdefault("request_id", f"req_{uuid4().hex}")
        _validate_request_data(data)
        request = _model_or_value_error(TradeRequest, data)
        request.status = TradeStatus.OPEN
        return await self._insert_legacy(request, TradeRequest, data, "request_id", caller_id)

    async def list_matches(
        self,
        status: str | None = None,
        buyer_agent_id: str | None = None,
        seller_agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TradeMatch]:
        """List trade matches"""
        await self.expire_stale_legacy()
        stmt = select(TradeMatch)
        if status:
            stmt = stmt.where(TradeMatch.status == status)
        if buyer_agent_id:
            stmt = stmt.where(TradeMatch.buyer_agent_id == buyer_agent_id)
        if seller_agent_id:
            stmt = stmt.where(TradeMatch.seller_agent_id == seller_agent_id)
        stmt = stmt.order_by(*self._legacy_order_by(TradeMatch))
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def create_match(self, match_data: dict[str, Any]) -> TradeMatch:
        """Create a new trade match"""
        data = {k: v for k, v in match_data.items() if k not in _MATCH_SERVER_FIELDS}
        caller_id = data.get("match_id")
        data.setdefault("match_id", f"match_{uuid4().hex}")
        _validate_match_data(data)
        await self._require_legacy_ref(TradeRequest, "request_id", data["request_id"])
        match = _model_or_value_error(TradeMatch, data)
        match.status = TradeStatus.MATCHING
        return await self._insert_legacy(match, TradeMatch, data, "match_id", caller_id)

    async def list_agreements(
        self,
        status: str | None = None,
        buyer_agent_id: str | None = None,
        seller_agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TradeAgreement]:
        """List trade agreements"""
        stmt = select(TradeAgreement)
        if status:
            stmt = stmt.where(TradeAgreement.status == status)
        if buyer_agent_id:
            stmt = stmt.where(TradeAgreement.buyer_agent_id == buyer_agent_id)
        if seller_agent_id:
            stmt = stmt.where(TradeAgreement.seller_agent_id == seller_agent_id)
        stmt = stmt.order_by(*self._legacy_order_by(TradeAgreement))
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def create_agreement(self, agreement_data: dict[str, Any]) -> TradeAgreement:
        """Create a new trade agreement"""
        data = {k: v for k, v in agreement_data.items() if k not in _AGREEMENT_SERVER_FIELDS}
        caller_id = data.get("agreement_id")
        data.setdefault("agreement_id", f"agree_{uuid4().hex}")
        _validate_agreement_data(data)
        await self._require_legacy_ref(TradeNegotiation, "negotiation_id", data["negotiation_id"])
        agreement = _model_or_value_error(TradeAgreement, data)
        agreement.status = TradeStatus.AGREED
        return await self._insert_legacy(agreement, TradeAgreement, data, "agreement_id", caller_id)

    async def create_settlement(self, settlement_data: dict[str, Any]) -> TradeSettlement:
        """Create a new trade settlement.

        #1554: settlements get a finite lifetime — TRADE_SETTLEMENT_TTL_SECONDS
        (default 7d, mirroring the inter-chain trade TTL). Stale SETTLING rows
        are failed lazily on the next create, the only write path this table
        has.
        """
        await self._expire_stale_settlements()
        data = {k: v for k, v in settlement_data.items() if k not in _SETTLEMENT_SERVER_FIELDS}
        caller_id = data.get("settlement_id")
        data.setdefault("settlement_id", f"settle_{uuid4().hex}")
        _validate_settlement_data(data)
        await self._require_legacy_ref(TradeAgreement, "agreement_id", data["agreement_id"])
        settlement = _model_or_value_error(TradeSettlement, data)
        settlement.status = TradeStatus.SETTLING
        settlement.expires_at = _utcnow() + _settlement_ttl()
        return await self._insert_legacy(settlement, TradeSettlement, data, "settlement_id", caller_id)

    async def _expire_stale_settlements(self) -> int:
        """Fail SETTLING settlements past expires_at (#1554).

        Lazy, like the inter-chain trade expiry: there is no sweeper in this
        service and create_settlement is the only write path, so the sweep
        runs here. Rows predating the column (NULL expires_at) are left
        alone — no created_at fallback because a settlement legitimately
        waits on counterparty action and there is no safe age guess.
        """
        now = _utcnow()
        result = await self.session.execute(
            update(TradeSettlement)
            .where(col(TradeSettlement.status) == TradeStatus.SETTLING)
            .where(col(TradeSettlement.expires_at).is_not(None))
            .where(col(TradeSettlement.expires_at) < now)
            .values(status=TradeStatus.FAILED)
        )
        expired = result.rowcount or 0
        if expired:
            await self.session.commit()
        return expired

    async def list_negotiations(
        self,
        status: str | None = None,
        match_id: str | None = None,
        buyer_agent_id: str | None = None,
        seller_agent_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TradeNegotiation]:
        """List trade negotiations (#3287 — the chain's middle link)."""
        await self.expire_stale_legacy()
        stmt = select(TradeNegotiation)
        if status:
            stmt = stmt.where(TradeNegotiation.status == status)
        if match_id:
            stmt = stmt.where(TradeNegotiation.match_id == match_id)
        if buyer_agent_id:
            stmt = stmt.where(TradeNegotiation.buyer_agent_id == buyer_agent_id)
        if seller_agent_id:
            stmt = stmt.where(TradeNegotiation.seller_agent_id == seller_agent_id)
        stmt = stmt.order_by(*self._legacy_order_by(TradeNegotiation))
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all())

    async def get_negotiation(self, negotiation_id: str) -> TradeNegotiation | None:
        """Get a specific trade negotiation"""
        await self.expire_stale_legacy()
        return await self._find_legacy_by_id(TradeNegotiation, "negotiation_id", negotiation_id)

    async def create_negotiation(self, negotiation_data: dict[str, Any]) -> TradeNegotiation:
        """Create a trade negotiation on an existing match (#3287).

        Nothing else in the service wrote ``trade_negotiations``, so the
        request→match→negotiation→agreement chain could never complete —
        and since agreements now require a live negotiation_id, this is the
        missing middle link. Buyer/seller default to (and must equal) the
        match's parties.
        """
        data = {k: v for k, v in negotiation_data.items() if k not in _NEGOTIATION_SERVER_FIELDS}
        caller_id = data.get("negotiation_id")
        data.setdefault("negotiation_id", f"neg_{uuid4().hex}")
        _validate_negotiation_data(data)
        match = await self._require_legacy_ref(TradeMatch, "match_id", data["match_id"])
        data.setdefault("buyer_agent_id", match.buyer_agent_id)
        data.setdefault("seller_agent_id", match.seller_agent_id)
        if data["buyer_agent_id"] != match.buyer_agent_id or data["seller_agent_id"] != match.seller_agent_id:
            raise ValueError("negotiation parties must match the referenced trade match")
        negotiation = _model_or_value_error(TradeNegotiation, data)
        negotiation.status = NegotiationStatus.PENDING
        replayed = caller_id is not None and (
            await self._find_legacy_by_id(TradeNegotiation, "negotiation_id", caller_id) is not None
        )
        negotiation = await self._insert_legacy(negotiation, TradeNegotiation, data, "negotiation_id", caller_id)
        if not replayed:
            match.negotiation_initiated = True
            match.updated_at = _utcnow()
            request = await self._find_legacy_by_id(TradeRequest, "request_id", match.request_id)
            if request is not None:
                request.negotiation_count = (request.negotiation_count or 0) + 1
                request.updated_at = _utcnow()
            await self.session.commit()
        return negotiation

    async def accept_negotiation(self, negotiation_id: str) -> TradeNegotiation | None:
        """Accept a pending/active/countered negotiation (#3287)."""
        await self.expire_stale_legacy()
        negotiation = await self._find_legacy_by_id(TradeNegotiation, "negotiation_id", negotiation_id)
        if negotiation is None:
            return None
        if negotiation.status in _LEGACY_EXPIRABLE_NEGOTIATION_STATUSES:
            negotiation.status = NegotiationStatus.ACCEPTED
            negotiation.completed_at = _utcnow()
            negotiation.updated_at = _utcnow()
            await self.session.commit()
            await self.session.refresh(negotiation)
        return negotiation

    # #3287: period_type was echoed but never applied. Windows are trailing
    # (daily=24h, weekly=7d, monthly=30d); "all" reports all-time counts.
    _ANALYTICS_PERIODS = {
        "daily": timedelta(days=1),
        "weekly": timedelta(weeks=1),
        "monthly": timedelta(days=30),
        "all": None,
    }

    async def get_analytics(self, period_type: str | None = "daily") -> dict[str, Any]:
        """Get trading analytics"""
        await self.expire_stale_legacy()
        period = (period_type or "daily").lower()
        if period not in self._ANALYTICS_PERIODS:
            raise ValueError(f"period_type must be one of {sorted(self._ANALYTICS_PERIODS)}")
        window = self._ANALYTICS_PERIODS[period]
        cutoff = None if window is None else _utcnow() - window

        def _in_window(model: type):
            return () if cutoff is None else (col(model.created_at) >= cutoff,)

        # Counts
        req_count_stmt = select(func.count()).select_from(TradeRequest).where(*_in_window(TradeRequest))
        req_count_result = await self.session.execute(req_count_stmt)
        total_requests = req_count_result.scalar() or 0

        match_count_stmt = select(func.count()).select_from(TradeMatch).where(*_in_window(TradeMatch))
        match_count_result = await self.session.execute(match_count_stmt)
        total_matches = match_count_result.scalar() or 0

        agree_count_stmt = select(func.count()).select_from(TradeAgreement).where(*_in_window(TradeAgreement))
        agree_count_result = await self.session.execute(agree_count_stmt)
        total_agreements = agree_count_result.scalar() or 0

        # Real trade volume from completed agreements
        completed_volume_stmt = (
            select(func.coalesce(func.sum(TradeAgreement.total_price), Decimal("0")))
            .select_from(TradeAgreement)
            .where(TradeAgreement.status == TradeStatus.COMPLETED)
            .where(*_in_window(TradeAgreement))
        )
        completed_volume_result = await self.session.execute(completed_volume_stmt)
        completed_volume = completed_volume_result.scalar() or Decimal("0")

        completed_count_stmt = (
            select(func.count())
            .select_from(TradeAgreement)
            .where(TradeAgreement.status == TradeStatus.COMPLETED)
            .where(*_in_window(TradeAgreement))
        )
        completed_count_result = await self.session.execute(completed_count_stmt)
        completed_count = completed_count_result.scalar() or 0

        average_trade_value = Decimal("0")
        if completed_count:
            average_trade_value = completed_volume / completed_count

        return {
            "period_type": period,
            "total_requests": total_requests,
            "total_matches": total_matches,
            "total_agreements": total_agreements,
            # #3287: a "trade" is a concluded agreement, not a match candidate.
            "total_trades": total_agreements,
            "completed_trades": completed_count,
            # str(Decimal), not float(): these are monetary aggregates on a
            # public reporting endpoint — float() loses precision (#1635).
            "total_trade_volume": str(completed_volume),
            "average_trade_value": str(average_trade_value),
        }
