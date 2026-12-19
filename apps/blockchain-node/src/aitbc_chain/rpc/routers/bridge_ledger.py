"""Shared transfer-ledger routes — ``/bridge/ledger/*`` (issue #696, decision A).

The ledger is an HTTP surface hosted inside the designated host's
``aitbc-blockchain-rpc`` process — a router mount, not a new unit. It
stores ``cross_chain_transfer`` rows in this host's own chain store for
BOTH chain-pair directions; sharing happens over this surface, not the
database. Remote rpcs keep their local row as a write-through cache and
poll ``GET /pending`` for the relayer worklist.

Auth: the existing rpc API key (``BLOCKCHAIN_RPC_API_KEY``, ``X-API-Key``)
via ``verify_rpc_api_key`` — the same dependency the escrow routes use.
"""

from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from aitbc.rate_limiting import rate_limit

from ...chain_isolation_metrics import known_chain_ids
from ...config import settings
from ...logger import get_logger
from ..escrow_routes import verify_rpc_api_key

_logger = get_logger(__name__)

router = APIRouter(prefix="/bridge/ledger", tags=["bridge-ledger"], dependencies=[Depends(verify_rpc_api_key)])


def _validate_ledger_chain_id(chain_id: str, field: str) -> None:
    """Reject a chain id outside the configured chain sets at register (#3906).

    ``source_chain``/``target_chain`` land verbatim in ``cross_chain_transfer``
    rows and feed the bridge gauges — an unvalidated string becomes a metric
    label and a worklist key. The allowed set is locally served chains plus
    configured bridge peers (``known_chain_ids``). Validation only applies
    once ``bridge_supported_chains`` is configured — the same
    configured-means-enforced convention as the bridge release guards — so
    unconfigured deployments and tests keep the permissive path.
    """
    if not (getattr(settings, "bridge_supported_chains", "") or "").strip():
        return
    if chain_id not in known_chain_ids():
        raise HTTPException(status_code=400, detail=f"{field} '{chain_id}' is not a configured chain")


# Monotonic lifecycle ranks. pending/locked are interchangeable intake
# states; confirmed is relayed; completed/failed/refunded are terminal.
# A different-status writeback must strictly increase the rank — the same
# status is an idempotent no-op, anything else 400s.
_STATUS_RANK = {
    "pending": 0,
    "locked": 0,
    "confirmed": 1,
    "completed": 2,
    "failed": 2,
    "refunded": 2,
}


class LedgerRegisterRequest(BaseModel):
    """Intake upsert — the CrossChainTransfer record fields."""

    transfer_id: str = Field(..., min_length=1)
    source_chain: str = Field(..., min_length=1)
    target_chain: str = Field(..., min_length=1)
    sender: str = Field(..., min_length=1)
    recipient: str = Field(..., min_length=1)
    amount: int = Field(..., ge=0)
    asset: str = Field(default="native")
    status: str = Field(default="pending")
    source_tx_hash: str | None = None
    lock_time: datetime | None = None
    release_amount: int | None = None


class LedgerStatusRequest(BaseModel):
    """Relayer writeback — monotonic status plus proof/release anchors."""

    status: str = Field(..., min_length=1)
    target_tx_hash: str | None = None
    proof_hash: str | None = None
    confirm_time: datetime | None = None


class LedgerSwapRegisterRequest(BaseModel):
    """Swap quote upsert — the CrossChainSwap record fields (#4754).

    The ledger copy carries quote metadata only; readers derive live status
    from the linked ``cross_chain_transfer`` row, so ``status`` here is the
    intake-time value and never the answer.
    """

    swap_id: str = Field(..., min_length=1)
    transfer_id: str = Field(..., min_length=1)
    chain_id: str = Field(..., min_length=1)
    from_chain: str = Field(..., min_length=1)
    to_chain: str = Field(..., min_length=1)
    from_token: str = Field(..., min_length=1)
    to_token: str = Field(..., min_length=1)
    amount: str = "0"
    amount_units: int = Field(default=0, ge=0)
    expected_amount: str | None = None
    min_amount: str | None = None
    rate: float = 1.0
    total_fees: str = "0"
    slippage_tolerance: float = 0.01
    user_address: str = Field(..., min_length=1)
    recipient: str = Field(..., min_length=1)
    status: str = Field(default="pending")
    error: str | None = None
    created_at: datetime | None = None
    completed_at: datetime | None = None


def _row(record: Any) -> dict[str, Any]:
    return {
        "transfer_id": record.transfer_id,
        "source_chain": record.source_chain,
        "target_chain": record.target_chain,
        "sender": record.sender,
        "recipient": record.recipient,
        "amount": record.amount,
        "release_amount": record.release_amount,
        "asset": record.asset,
        "status": record.status,
        "source_tx_hash": record.source_tx_hash,
        "target_tx_hash": record.target_tx_hash,
        "proof_hash": record.proof_hash,
        "lock_time": record.lock_time.isoformat() if record.lock_time else None,
        "confirm_time": record.confirm_time.isoformat() if record.confirm_time else None,
    }


@router.post("/register", summary="Register a pending transfer (idempotent upsert)")
@rate_limit(rate=60, per=60)
def ledger_register_route(request: Request, body: LedgerRegisterRequest) -> dict[str, Any]:
    """Upsert the intake transfer row keyed on ``transfer_id``.

    A re-register of an existing row returns it unchanged — the service
    never regresses a status the relayer already advanced.

    #4882: the insert is a database-level ``ON CONFLICT DO NOTHING`` upsert,
    not check-then-insert — two concurrent registers of the same
    ``transfer_id`` can both observe "no row" on a pre-read and race to
    insert, and the loser used to surface an IntegrityError as a 503. With
    the conflict clause the loser's insert is a no-op and it re-reads the
    winner's row, so every caller gets a successful idempotent response.
    On conflict the stored row always wins wholesale: intake fields are
    immutable on replay and lifecycle status is owned exclusively by the
    monotonic ``/{transfer_id}/status`` writeback, so a replay can never
    overwrite terminal state.
    """
    _validate_ledger_chain_id(body.source_chain, "source_chain")
    _validate_ledger_chain_id(body.target_chain, "target_chain")
    try:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from sqlalchemy.engine import CursorResult

        from ...base_models import CrossChainTransfer
        from ...database import session_scope

        with session_scope() as session:
            result = session.execute(
                sqlite_insert(CrossChainTransfer)
                .values(
                    transfer_id=body.transfer_id,
                    source_chain=body.source_chain,
                    target_chain=body.target_chain,
                    sender=body.sender,
                    recipient=body.recipient,
                    amount=body.amount,
                    asset=body.asset,
                    status=body.status if body.status in _STATUS_RANK else "pending",
                    source_tx_hash=body.source_tx_hash,
                    lock_time=body.lock_time,
                    release_amount=body.release_amount,
                )
                .on_conflict_do_nothing(index_elements=["transfer_id"])
            )
            created = cast(CursorResult[Any], result).rowcount == 1
            session.commit()
            record = session.get(CrossChainTransfer, body.transfer_id)
            return {"transfer": _row(record), "created": created}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger register failed for %s: %s", body.transfer_id, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e


# /pending worklist budget (BRIDGE-LEDGER-PENDING-UNBOUNDED, #1598): the
# relayer polls this on every pass, so an unbounded ``status='pending'`` scan
# hydrated the whole backlog per poll. ``limit`` is clamped like the sibling
# ``/bridge/transfers`` list; the backlog drains over successive polls because
# confirmed rows leave the pending set.
_LEDGER_PENDING_DEFAULT_LIMIT = 500
_LEDGER_PENDING_MAX_LIMIT = 1000


@router.get("/pending", summary="Relayer worklist for a target chain")
@rate_limit(rate=120, per=60)
def ledger_pending_route(request: Request, target_chain: str, limit: int = _LEDGER_PENDING_DEFAULT_LIMIT) -> dict[str, Any]:
    """Rows whose ``target_chain`` matches and status is ``pending``.

    This replaces the relayer's local ``status='pending'`` scan. Bounded by
    ``limit`` (default 500, hard cap 1000) with a stable oldest-first order —
    ``lock_time`` then ``transfer_id`` — so a backlog larger than the window
    still drains FIFO across polls. ``truncated`` reports that more pending
    rows remain beyond the returned page.
    """
    limit = max(1, min(limit, _LEDGER_PENDING_MAX_LIMIT))
    try:
        from sqlmodel import col, select

        from ...base_models import CrossChainTransfer
        from ...database import session_scope

        with session_scope() as session:
            stmt = (
                select(CrossChainTransfer)
                .where(
                    CrossChainTransfer.target_chain == target_chain,
                    CrossChainTransfer.status == "pending",
                )
                .order_by(col(CrossChainTransfer.lock_time).asc(), CrossChainTransfer.transfer_id)
                # Fetch one extra row to detect a truncated backlog without a
                # second count query.
                .limit(limit + 1)
            )
            rows = session.exec(stmt).all()
        truncated = len(rows) > limit
        rows = rows[:limit]
        transfers = [_row(r) for r in rows]
        return {"transfers": transfers, "count": len(transfers), "limit": limit, "truncated": truncated}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger pending poll failed for target %s: %s", target_chain, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e


@router.post("/{transfer_id}/status", summary="Monotonic status writeback")
@rate_limit(rate=60, per=60)
def ledger_status_route(request: Request, transfer_id: str, body: LedgerStatusRequest) -> dict[str, Any]:
    """Advance a row's status — pending→confirmed→completed (or terminal).

    Same-status writebacks are idempotent no-ops; any transition that is
    not strictly monotonic is rejected with 400.
    """
    new_status = body.status
    if new_status not in _STATUS_RANK:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{new_status}' (allowed: {sorted(_STATUS_RANK)})",
        )
    try:
        from ...base_models import CrossChainTransfer
        from ...database import session_scope

        with session_scope() as session:
            record = session.get(CrossChainTransfer, transfer_id)
            if record is None:
                raise HTTPException(status_code=404, detail=f"Transfer not found: {transfer_id}")
            if record.status != new_status and _STATUS_RANK[new_status] <= _STATUS_RANK.get(record.status, 0):
                raise HTTPException(
                    status_code=400,
                    detail=(f"Out-of-order status transition: {record.status} -> {new_status} (writeback is monotonic only)"),
                )
            record.status = new_status
            if body.target_tx_hash is not None:
                record.target_tx_hash = body.target_tx_hash
            if body.proof_hash is not None:
                record.proof_hash = body.proof_hash
            if body.confirm_time is not None:
                record.confirm_time = body.confirm_time
            session.add(record)
            session.commit()
            session.refresh(record)
            return {"transfer": _row(record)}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger status writeback failed for %s: %s", transfer_id, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e


def _swap_row(record: Any) -> dict[str, Any]:
    return {
        "swap_id": record.swap_id,
        "transfer_id": record.transfer_id,
        "chain_id": record.chain_id,
        "from_chain": record.from_chain,
        "to_chain": record.to_chain,
        "from_token": record.from_token,
        "to_token": record.to_token,
        "amount": record.amount,
        "amount_units": record.amount_units,
        "expected_amount": record.expected_amount,
        "min_amount": record.min_amount,
        "rate": record.rate,
        "total_fees": record.total_fees,
        "slippage_tolerance": record.slippage_tolerance,
        "user_address": record.user_address,
        "recipient": record.recipient,
        "status": record.status,
        "error": record.error,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "completed_at": record.completed_at.isoformat() if record.completed_at else None,
    }


@router.get("/{transfer_id}", summary="Read a single transfer row")
@rate_limit(rate=120, per=60)
def ledger_read_route(request: Request, transfer_id: str) -> dict[str, Any]:
    """Single-row read — the transplant-script replacement."""
    try:
        from ...base_models import CrossChainTransfer
        from ...database import session_scope

        with session_scope() as session:
            record = session.get(CrossChainTransfer, transfer_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Transfer not found: {transfer_id}")
        return {"transfer": _row(record)}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger read failed for %s: %s", transfer_id, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e


@router.post("/swap/register", summary="Register a swap quote row (idempotent upsert)")
@rate_limit(rate=60, per=60)
def ledger_swap_register_route(request: Request, body: LedgerSwapRegisterRequest) -> dict[str, Any]:
    """Upsert the intake swap row keyed on ``swap_id`` (#4754).

    Same write-through semantics as ``/register``: a re-register returns the
    stored row unchanged — quote fields are immutable and live status is
    always re-derived from the linked transfer, never from this row. The
    insert is likewise a database-level ``ON CONFLICT DO NOTHING`` upsert
    (#4882) so concurrent duplicate registers cannot race into a 503.
    """
    try:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from sqlalchemy.engine import CursorResult

        from ...base_models import CrossChainSwap
        from ...database import session_scope

        with session_scope() as session:
            result = session.execute(
                sqlite_insert(CrossChainSwap)
                .values(
                    swap_id=body.swap_id,
                    transfer_id=body.transfer_id,
                    chain_id=body.chain_id,
                    from_chain=body.from_chain,
                    to_chain=body.to_chain,
                    from_token=body.from_token,
                    to_token=body.to_token,
                    amount=body.amount,
                    amount_units=body.amount_units,
                    expected_amount=body.expected_amount,
                    min_amount=body.min_amount,
                    rate=body.rate,
                    total_fees=body.total_fees,
                    slippage_tolerance=body.slippage_tolerance,
                    user_address=body.user_address,
                    recipient=body.recipient,
                    status=body.status or "pending",
                    error=body.error,
                    created_at=body.created_at or datetime.now(UTC),
                    completed_at=body.completed_at,
                )
                .on_conflict_do_nothing(index_elements=["swap_id"])
            )
            created = cast(CursorResult[Any], result).rowcount == 1
            session.commit()
            record = session.get(CrossChainSwap, body.swap_id)
            return {"swap": _swap_row(record), "created": created}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger swap register failed for %s: %s", body.swap_id, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e


@router.get("/swap/{swap_id}", summary="Read a single swap row")
@rate_limit(rate=120, per=60)
def ledger_swap_read_route(request: Request, swap_id: str) -> dict[str, Any]:
    """Single-row read — matches ``swap_id`` OR ``transfer_id`` like the local lookup."""
    try:
        from sqlmodel import or_, select

        from ...base_models import CrossChainSwap
        from ...database import session_scope

        with session_scope() as session:
            record = session.exec(
                select(CrossChainSwap).where(or_(CrossChainSwap.swap_id == swap_id, CrossChainSwap.transfer_id == swap_id))
            ).first()
        if record is None:
            raise HTTPException(status_code=404, detail=f"Swap not found: {swap_id}")
        return {"swap": _swap_row(record)}
    except HTTPException:
        raise
    except Exception as e:
        _logger.exception("Ledger swap read failed for %s: %s", swap_id, e)
        raise HTTPException(status_code=503, detail="Ledger store unavailable") from e
