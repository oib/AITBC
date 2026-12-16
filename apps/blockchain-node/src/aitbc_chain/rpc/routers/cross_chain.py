"""Cross-chain swap and bridge endpoints backed by the real bridge (GAP-47).

These endpoints replace the earlier in-memory simulation that returned
fabricated ``0xfrom…`` / ``0xsrc…`` hashes. Every swap and bridge created
here runs ``CrossChainBridge.initiate_transfer``: the sender's signature is
verified, funds are locked on the source chain through a real ``BRIDGE_LOCK``
transaction, and the returned ``source_tx_hash`` is the actual transaction
hash under which the lock is recorded and sealed into a block.

Settlement then follows the genuine bridge lifecycle — ``pending`` until the
lock is sealed and reaches finality, ``confirmed`` after proof verification
releases funds on the target chain, ``completed`` once the release
transaction is sealed, ``failed``/``refunded`` on real failure paths. Nothing
here claims a terminal state the bridge did not reach; when release
infrastructure (validators, finality headers, the relayer, or the release
fence) is not operational, records simply stay in their honest intermediate
state.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request
from sqlmodel import col, func, select
from sqlalchemy.exc import SQLAlchemyError

from aitbc.rate_limiting import rate_limit

from ...config import settings
from ...cross_chain import bridge_ledger
from ...cross_chain.bridge_transfer_intake import _bridge_supported_targets
from ...cross_chain.bridge_types import BridgeStatus, BridgeTransfer
from ...logger import get_logger
from ...models import CrossChainSwap, CrossChainTransfer, Transaction
from ..utils import (
    apply_replay_guard_fields,
    get_supported_chains,
    record_guard_outcome,
    validate_chain_id,
    verify_signed_request_with_freshness,
)

_logger = get_logger(__name__)

router = APIRouter(tags=["cross-chain"])

# Terminal transfer states — a swap/bridge in one of these will not change again.
_TERMINAL_STATES = {"completed", "failed", "refunded"}


def _get_bridge() -> Any:
    from ...cross_chain.bridge import get_cross_chain_bridge

    bridge = get_cross_chain_bridge()
    if not bridge:
        raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
    return bridge


def _swap_rates() -> dict[str, float]:
    """Operator-configured swap rates ("from::to=rate,..." in settings)."""
    rates: dict[str, float] = {}
    raw = getattr(settings, "cross_chain_swap_rates", "") or ""
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        pair, _, value = entry.partition("=")
        try:
            rates[pair.strip()] = float(value)
        except ValueError:
            _logger.warning("Ignoring unparseable cross_chain_swap_rates entry: %s", entry)
    return rates


def _quote_swap_rate(from_chain: str, to_chain: str, from_token: str, to_token: str) -> float:
    """Return the configured swap rate for a pair.

    Same-asset pairs settle at parity (rate 1.0) — locking AIT on one chain
    and releasing AIT on another is a genuine 1:1 claim. Different assets
    need an operator-configured rate; there is no AMM to derive one from, so
    the endpoint refuses the swap instead of inventing a price.
    """
    rates = _swap_rates()
    pair = f"{from_chain}::{to_chain}"
    if pair in rates:
        return rates[pair]
    token_pair = f"{from_chain}:{from_token}::{to_chain}:{to_token}"
    if token_pair in rates:
        return rates[token_pair]
    if from_token == to_token:
        return 1.0
    raise HTTPException(
        status_code=400,
        detail=(
            f"No swap rate configured for {from_token}@{from_chain} -> {to_token}@{to_chain}; "
            "set CROSS_CHAIN_SWAP_RATES (e.g. 'ait-mainnet::ait-side=1.05')"
        ),
    )


def _require_amount_units(value: Any, field: str = "amount", allow_zero: bool = False) -> int:
    """Coerce the request amount to positive integer compute-units.

    Bridge endpoints take compute-units (1 AIT = 36_000_000 units), the same
    unit ``/rpc/transaction`` and ``/rpc/bridge/lock`` use. Decimal-looking
    input is rejected so "100" (units) is never confused with "100.0" AIT.
    ``allow_zero`` accepts 0 for optional bounds such as ``min_amount``.
    """
    if isinstance(value, bool) or value is None:
        raise HTTPException(status_code=400, detail=f"{field} is required (integer compute-units)")
    if isinstance(value, int):
        units = value
    elif isinstance(value, str) and value.strip().isdigit():
        units = int(value.strip())
    else:
        raise HTTPException(
            status_code=400,
            detail=f"{field} must be integer compute-units (1 AIT = 36,000,000 units)",
        )
    if units < 0 or (units == 0 and not allow_zero):
        raise HTTPException(status_code=400, detail=f"{field} must be positive")
    return units


def _parse_slippage_tolerance(value: Any) -> float:
    """Slippage tolerance must be a finite fraction in [0, 1] (#2636).

    The bare ``float()`` this replaces answered 500 on garbage and happily
    accepted NaN, infinities and negatives — all of which then got signed
    into the swap payload.
    """
    if value is None:
        return 0.01
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail="slippage_tolerance must be a finite fraction in [0, 1]")
    try:
        tolerance = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=400, detail="slippage_tolerance must be a finite fraction in [0, 1]") from None
    if not tolerance.is_finite() or tolerance < 0 or tolerance > 1:
        raise HTTPException(status_code=400, detail="slippage_tolerance must be a finite fraction in [0, 1]")
    return float(tolerance)


def _lock_transfer(
    *,
    request_data: dict[str, Any],
    sign_data: dict[str, Any],
    source_chain: str,
    target_chain: str,
    sender: str,
    recipient: str,
    amount_units: int,
    asset: str,
    signature: str,
    release_amount_units: int | None = None,
) -> Any:
    """Verify the sender signature over ``sign_data`` and run a real bridge lock.

    The bridge endpoint signs the same six-field payload as ``/rpc/bridge/lock``;
    the swap endpoint signs its nine-field request (which includes the chain
    pair, tokens, amount, min_amount and slippage). Either way the signature
    authorizes exactly the operation the wallet approved.

    SEC-REPLAY-2: like ``/bridge/lock`` a body carrying ``issued_at``/``nonce``
    gets both inside the signed dict and is freshness- + nonce-checked against
    the shared store (keyed ``crosschain-lock:<sender>:<nonce>``); the old form
    stays accepted until ``CROSS_CHAIN_REQUIRE_REPLAY_GUARD`` is set.
    """
    # Same pause fence as /bridge/lock — swaps and cross-chain bridges are
    # lock requests too (they end in initiate_transfer), so they refuse 503
    # while BRIDGE_LOCKS_PAUSED is set.
    if getattr(settings, "bridge_locks_paused", False):
        from ...cross_chain.bridge_types import BRIDGE_LOCKS_PAUSED_DETAIL

        raise HTTPException(status_code=503, detail=BRIDGE_LOCKS_PAUSED_DETAIL)
    bridge = _get_bridge()
    if not validate_chain_id(source_chain):
        raise HTTPException(
            status_code=400,
            detail=f"Source chain '{source_chain}' not in supported_chains (allowed: {get_supported_chains()})",
        )
    supported_targets = _bridge_supported_targets()
    if supported_targets and target_chain not in supported_targets:
        raise HTTPException(
            status_code=400,
            detail=f"Target chain '{target_chain}' not in bridge_supported_chains (allowed: {supported_targets})",
        )
    if not signature:
        raise HTTPException(status_code=403, detail="Signature required for cross-chain lock")
    sign_data, guarded = apply_replay_guard_fields(
        request_data,
        sign_data,
        require_guard=getattr(settings, "cross_chain_require_replay_guard", False),
        label="Cross-chain locks",
        endpoint="cross_chain_lock",
    )
    verify_signed_request_with_freshness(
        sender,
        signature,
        sign_data,
        guarded=guarded,
        nonce_key=f"crosschain-lock:{sender.lower()}:{sign_data.get('nonce')}",
    )
    record_guard_outcome("cross_chain_lock", guarded=guarded)
    try:
        return bridge.initiate_transfer(
            source_chain=source_chain,
            target_chain=target_chain,
            sender=sender.lower(),
            recipient=recipient.lower(),
            amount=amount_units,
            asset=asset,
            release_amount=release_amount_units,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _lock_block_height(bridge: Any, source_chain: str, source_tx_hash: str | None) -> int | None:
    """Return the block height the lock tx was sealed at, or None if unsealed."""
    if not source_tx_hash:
        return None
    try:
        with bridge._session_for(source_chain) as session:
            tx = session.exec(
                select(Transaction.block_height).where(
                    Transaction.chain_id == source_chain,
                    Transaction.tx_hash == source_tx_hash,
                )
            ).first()
        return int(tx) if tx is not None else None
    # lookup probe failure reports unknown height
    except Exception as e:  # noqa: BLE001
        _logger.debug("source tx height lookup failed: %s", type(e).__name__)
        return None


def _find_transfer(bridge: Any, transfer_id: str) -> Any | None:
    """Find a transfer record across all chains this node knows about."""
    transfer = bridge.get_transfer(transfer_id)
    if transfer is not None:
        return transfer
    for chain_id in bridge._known_chains():
        if not bridge._chain_db_ready(chain_id):
            continue
        transfer = bridge.get_transfer(transfer_id, chain_id=chain_id)
        if transfer is not None:
            return transfer
    return None


def _with_ledger_completion(transfer: BridgeTransfer) -> BridgeTransfer:
    """Resolve a stale status view without changing the local bridge state."""
    if transfer.status.value in _TERMINAL_STATES:
        return transfer
    row = bridge_ledger.fetch_transfer(transfer.transfer_id)
    if row is None or row.get("status") != "completed":
        return transfer
    if (row.get("transfer_id"), row.get("source_chain"), row.get("target_chain")) != (
        transfer.transfer_id,
        transfer.source_chain,
        transfer.target_chain,
    ):
        return transfer
    target_hash = row.get("target_tx_hash")
    if not isinstance(target_hash, str) or not target_hash.strip():
        return transfer
    confirm_time = row.get("confirm_time")
    try:
        completed_at = datetime.fromisoformat(confirm_time) if isinstance(confirm_time, str) else None
    except ValueError:
        completed_at = None
    if completed_at is not None and completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=UTC)
    return replace(transfer, status=BridgeStatus.completed, target_tx_hash=target_hash, confirm_time=completed_at)


def _transfer_status_payload(transfer: Any, bridge: Any) -> dict[str, Any]:
    lock_height = _lock_block_height(bridge, transfer.source_chain, transfer.source_tx_hash)
    return {
        "success": True,
        "transfer_id": transfer.transfer_id,
        "status": transfer.status.value,
        "source_chain": transfer.source_chain,
        "target_chain": transfer.target_chain,
        "sender": transfer.sender,
        "recipient": transfer.recipient,
        "amount": transfer.amount,
        "asset": transfer.asset,
        "source_tx_hash": transfer.source_tx_hash,
        "target_tx_hash": transfer.target_tx_hash,
        "lock_time": transfer.lock_time.isoformat() if transfer.lock_time else None,
        "confirm_time": transfer.confirm_time.isoformat() if transfer.confirm_time else None,
        "lock_block_height": lock_height,
        "lock_sealed": lock_height is not None,
    }


def _swap_status_payload(swap: CrossChainSwap, bridge: Any, *, read_ledger: bool = False) -> dict[str, Any]:
    """Merge the swap quote row with the live bridge transfer state."""
    transfer = bridge.get_transfer(swap.transfer_id, chain_id=swap.chain_id)
    status = swap.status
    to_tx_hash = None
    from_tx_hash = swap.transfer_id
    completed_at = swap.completed_at.isoformat() if swap.completed_at else None
    lock_height = None
    if transfer is not None:
        local_transfer = transfer
        if read_ledger and swap.status not in _TERMINAL_STATES:
            transfer = _with_ledger_completion(transfer)
        status = transfer.status.value
        from_tx_hash = transfer.source_tx_hash or swap.transfer_id
        to_tx_hash = transfer.target_tx_hash
        lock_height = _lock_block_height(bridge, transfer.source_chain, transfer.source_tx_hash)
        if transfer is not local_transfer:
            completed_at = transfer.confirm_time.isoformat() if transfer.confirm_time else None
        elif status in _TERMINAL_STATES and swap.status != status:
            # Opportunistically persist the terminal state so list views stay correct.
            try:
                with bridge._session_for(swap.chain_id) as session:
                    record = session.get(CrossChainSwap, swap.swap_id)
                    if record is not None:
                        record.status = status
                        if status == "completed" and record.completed_at is None:
                            record.completed_at = transfer.confirm_time or datetime.now(UTC)
                            completed_at = record.completed_at.isoformat()
                        session.add(record)
                        session.commit()
            except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
                _logger.debug("Failed to persist swap status for %s", swap.swap_id)
    return {
        "success": True,
        "swap_id": swap.swap_id,
        "transfer_id": swap.transfer_id,
        "from_chain": swap.from_chain,
        "to_chain": swap.to_chain,
        "from_token": swap.from_token,
        "to_token": swap.to_token,
        "amount": swap.amount,
        "amount_units": swap.amount_units,
        "expected_amount": swap.expected_amount,
        "actual_amount": swap.expected_amount if status == "completed" else None,
        "min_amount": swap.min_amount,
        "rate": swap.rate,
        "total_fees": swap.total_fees,
        "slippage_tolerance": swap.slippage_tolerance,
        "user_address": swap.user_address,
        "recipient": swap.recipient,
        "status": status,
        "error": swap.error,
        "from_tx_hash": from_tx_hash,
        "to_tx_hash": to_tx_hash,
        "lock_block_height": lock_height,
        "lock_sealed": lock_height is not None,
        "created_at": swap.created_at.isoformat() if swap.created_at else None,
        "completed_at": completed_at,
    }


def _ledger_transfer_status_payload(row: dict[str, Any], bridge: Any) -> dict[str, Any]:
    """Transfer status built purely from a shared-ledger row (#4754).

    Used when this node holds no local ``cross_chain_transfer`` row — the
    ledger is the only place the status exists. ``lock_block_height`` is
    still probed against the local source-chain store and honestly reports
    ``None`` when this node does not host it.
    """
    source_tx_hash = row.get("source_tx_hash")
    lock_height = (
        _lock_block_height(bridge, str(row.get("source_chain") or ""), source_tx_hash)
        if isinstance(source_tx_hash, str) and source_tx_hash
        else None
    )
    return {
        "success": True,
        "transfer_id": row.get("transfer_id"),
        "status": row.get("status"),
        "source_chain": row.get("source_chain"),
        "target_chain": row.get("target_chain"),
        "sender": row.get("sender"),
        "recipient": row.get("recipient"),
        "amount": row.get("amount"),
        "asset": row.get("asset") or "native",
        "source_tx_hash": source_tx_hash,
        "target_tx_hash": row.get("target_tx_hash"),
        "lock_time": row.get("lock_time"),
        "confirm_time": row.get("confirm_time"),
        "lock_block_height": lock_height,
        "lock_sealed": lock_height is not None,
    }


def _ledger_swap_status_payload(swap_row: dict[str, Any], transfer_row: dict[str, Any] | None, bridge: Any) -> dict[str, Any]:
    """Swap status from ledger rows — quote fields from the swap row, live
    lifecycle state re-derived from the linked transfer row (#4754)."""
    transfer_id = str(swap_row.get("transfer_id") or "")
    status = str(swap_row.get("status") or "pending")
    from_tx_hash = transfer_id
    to_tx_hash = None
    completed_at = swap_row.get("completed_at")
    source_tx_hash = None
    if transfer_row is not None:
        status = str(transfer_row.get("status") or status)
        source_tx_hash = transfer_row.get("source_tx_hash")
        from_tx_hash = source_tx_hash or transfer_id
        to_tx_hash = transfer_row.get("target_tx_hash")
        if status in _TERMINAL_STATES:
            completed_at = transfer_row.get("confirm_time") or completed_at
    expected = swap_row.get("expected_amount")
    lock_height = (
        _lock_block_height(bridge, str(swap_row.get("from_chain") or ""), source_tx_hash)
        if isinstance(source_tx_hash, str) and source_tx_hash
        else None
    )
    return {
        "success": True,
        "swap_id": swap_row.get("swap_id"),
        "transfer_id": transfer_id,
        "from_chain": swap_row.get("from_chain"),
        "to_chain": swap_row.get("to_chain"),
        "from_token": swap_row.get("from_token"),
        "to_token": swap_row.get("to_token"),
        "amount": swap_row.get("amount"),
        "amount_units": swap_row.get("amount_units"),
        "expected_amount": expected,
        "actual_amount": expected if status == "completed" else None,
        "min_amount": swap_row.get("min_amount"),
        "rate": swap_row.get("rate"),
        "total_fees": swap_row.get("total_fees"),
        "slippage_tolerance": swap_row.get("slippage_tolerance"),
        "user_address": swap_row.get("user_address"),
        "recipient": swap_row.get("recipient"),
        "status": status,
        "error": swap_row.get("error"),
        "from_tx_hash": from_tx_hash,
        "to_tx_hash": to_tx_hash,
        "lock_block_height": lock_height,
        "lock_sealed": lock_height is not None,
        "created_at": swap_row.get("created_at"),
        "completed_at": completed_at,
    }


@router.get("/cross-chain/rates", summary="Get cross-chain exchange rates")
@rate_limit(rate=50, per=60)
def get_cross_chain_rates(request: Request, from_chain: str | None = None, to_chain: str | None = None) -> dict[str, Any]:
    """Return operator-configured cross-chain swap rates.

    Same-asset pairs always settle at parity (1.0). Rates for other pairs
    come from ``cross_chain_swap_rates`` configuration — there is no
    fabricated demo table.
    """
    rates = _swap_rates()
    if from_chain and to_chain:
        key = f"{from_chain}::{to_chain}"
        if key in rates:
            return {"rates": {key: rates[key]}}
        return {
            "rates": {},
            "detail": f"No configured rate for {from_chain} -> {to_chain}; same-asset pairs settle at parity (1.0)",
        }
    return {
        "rates": rates,
        "parity": "same-asset pairs settle at rate 1.0",
        "configured": bool(rates),
    }


@router.post("/swap", summary="Create cross-chain swap")
@rate_limit(rate=20, per=60)
def create_cross_chain_swap(request: Request, swap_data: dict[str, Any]) -> dict[str, Any]:
    """Create a cross-chain swap: a signed, rate-quoted bridge lock.

    ``amount`` is integer compute-units locked on the source chain. The
    release amount is ``amount * rate`` — the rate is configured server-side
    (same-asset pairs settle at parity), never supplied by the caller, so a
    client cannot mint arbitrary target-chain value. ``min_amount`` is a real
    slippage guard: the swap is rejected when the quote falls below it.
    """
    from_chain = swap_data.get("from_chain")
    to_chain = swap_data.get("to_chain")
    from_token = swap_data.get("from_token")
    to_token = swap_data.get("to_token")
    sender = swap_data.get("sender") or swap_data.get("user_address")
    recipient = swap_data.get("recipient") or sender
    signature = swap_data.get("signature")
    slippage = _parse_slippage_tolerance(swap_data.get("slippage_tolerance"))

    if not all([from_chain, to_chain, from_token, to_token, sender, recipient]):
        raise HTTPException(
            status_code=400,
            detail="from_chain, to_chain, from_token, to_token and sender are required",
        )
    if from_chain == to_chain:
        raise HTTPException(status_code=400, detail="Source and target chains must be different")
    amount_units = _require_amount_units(swap_data.get("amount"))
    min_amount_units = 0
    if swap_data.get("min_amount") is not None:
        min_amount_units = _require_amount_units(swap_data.get("min_amount"), field="min_amount", allow_zero=True)

    rate = _quote_swap_rate(str(from_chain), str(to_chain), str(from_token), str(to_token))
    expected_units = int(Decimal(amount_units) * Decimal(str(rate)))
    if expected_units < min_amount_units:
        raise HTTPException(
            status_code=400,
            detail=f"Quoted amount {expected_units} is below min_amount {min_amount_units} (slippage protection)",
        )

    # The signature covers the request the wallet actually approved.
    sign_data = {
        "from_chain": from_chain,
        "to_chain": to_chain,
        "from_token": from_token,
        "to_token": to_token,
        "sender": sender,
        "recipient": recipient,
        "amount": amount_units,
        "min_amount": min_amount_units,
        "slippage_tolerance": slippage,
    }
    transfer = _lock_transfer(
        request_data=swap_data,
        sign_data=sign_data,
        source_chain=cast(str, from_chain),
        target_chain=cast(str, to_chain),
        sender=cast(str, sender),
        recipient=cast(str, recipient),
        amount_units=amount_units,
        asset=str(from_token),
        signature=str(signature) if signature else "",
        release_amount_units=expected_units,
    )

    bridge = _get_bridge()
    fee_units = amount_units * getattr(bridge, "BRIDGE_FEE_BASIS_POINTS", 10) // 10000
    swap_id = f"swap_{uuid.uuid4().hex[:12]}"
    swap_record: CrossChainSwap | None = None
    try:
        with bridge._session_for(str(from_chain)) as session:
            swap_record = CrossChainSwap(
                swap_id=swap_id,
                transfer_id=transfer.transfer_id,
                chain_id=str(from_chain),
                from_chain=str(from_chain),
                to_chain=str(to_chain),
                from_token=str(from_token),
                to_token=str(to_token),
                amount=str(Decimal(amount_units) / Decimal(36_000_000)),
                amount_units=amount_units,
                expected_amount=str(Decimal(expected_units) / Decimal(36_000_000)),
                min_amount=str(Decimal(min_amount_units) / Decimal(36_000_000)),
                rate=rate,
                total_fees=str(Decimal(fee_units) / Decimal(36_000_000)),
                slippage_tolerance=slippage,
                user_address=cast(str, sender),
                recipient=cast(str, recipient),
                status="pending",
            )
            session.add(swap_record)
            session.commit()
            # commit() expires every attribute; reload while the session is
            # still open so the detached record can feed register_swap().
            session.refresh(swap_record)
    except Exception as e:
        # The lock already happened — never pretend it did not. The caller
        # still needs the transfer id to reconcile it. The caught exception
        # does not belong in that answer though: it carries DSNs and internal
        # paths, and this route is reachable from the internet. It goes to the
        # log instead, via exception() so the traceback survives the move.
        #
        # detail stays a string literal on purpose. It is what the published
        # ErrorResponse schema declares, and scripts/openapi_error_responses.py
        # lifts literal details verbatim into the spec -- an f-string here
        # publishes the placeholders rather than the message. So the id travels
        # as a header, where a client can read it without parsing prose.
        _logger.exception("Swap record persist failed for transfer %s", transfer.transfer_id)
        raise HTTPException(
            status_code=500,
            detail="Swap locked on-chain but the swap record could not be stored; reconcile using the X-Transfer-Id header",
            headers={"X-Transfer-Id": transfer.transfer_id},
        ) from e

    # #4754: write-through the swap quote to the shared ledger so the swap
    # id resolves on nodes that never saw the intake — best-effort like the
    # transfer register inside initiate_transfer.
    if swap_record is not None and bridge_ledger.ledger_enabled():
        try:
            bridge_ledger.register_swap(swap_record)
        except Exception:  # noqa: BLE001
            _logger.exception("Swap ledger register failed for %s", swap_id)

    release_available, release_reason = bridge.release_availability(str(from_chain), str(to_chain))

    return {
        "success": True,
        "swap_id": swap_id,
        "transfer_id": transfer.transfer_id,
        "from_chain": from_chain,
        "to_chain": to_chain,
        "from_token": from_token,
        "to_token": to_token,
        "amount": str(Decimal(amount_units) / Decimal(36_000_000)),
        "amount_units": amount_units,
        "expected_amount": str(Decimal(expected_units) / Decimal(36_000_000)),
        "expected_amount_units": expected_units,
        "actual_amount": None,
        "min_amount": str(Decimal(min_amount_units) / Decimal(36_000_000)),
        "rate": rate,
        "total_fees": str(Decimal(fee_units) / Decimal(36_000_000)),
        "slippage_tolerance": slippage,
        "user_address": sender,
        "recipient": recipient,
        "status": transfer.status.value,
        "from_tx_hash": transfer.source_tx_hash,
        "to_tx_hash": None,
        "release_available": release_available,
        "release_note": release_reason,
        "created_at": datetime.now(UTC).isoformat(),
        "completed_at": None,
        "settlement": "bridge",
    }


@router.get("/cross-chain/swap/{swap_id}", summary="Get cross-chain swap status")
@rate_limit(rate=100, per=60)
def get_cross_chain_swap(request: Request, swap_id: str) -> dict[str, Any]:
    """Return the real status of a cross-chain swap."""
    bridge = _get_bridge()
    swap = None
    for chain_id in bridge._known_chains():
        if not bridge._chain_db_ready(chain_id):
            continue
        try:
            with bridge._session_for(chain_id) as session:
                record = session.exec(
                    select(CrossChainSwap).where((CrossChainSwap.swap_id == swap_id) | (CrossChainSwap.transfer_id == swap_id))
                ).first()
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as exc:
            _logger.warning("swap lookup: chain %s query failed: %s", chain_id, exc)
            continue
        if record is not None:
            swap = record
            break
    if swap is None:
        # #4754: the swap row is node-local service state — a store-less
        # follower 404s here even though the shared ledger holds the quote.
        # Resolve it (and the live status via the linked transfer) instead.
        swap_row = bridge_ledger.fetch_swap(swap_id)
        if swap_row is None:
            raise HTTPException(status_code=404, detail=f"Swap not found: {swap_id}")
        linked = swap_row.get("transfer_id")
        transfer_row = bridge_ledger.fetch_transfer(linked) if isinstance(linked, str) and linked else None
        return _ledger_swap_status_payload(swap_row, transfer_row, bridge)
    return _swap_status_payload(swap, bridge, read_ledger=True)


@router.get("/cross-chain/swaps", summary="List cross-chain swaps")
@rate_limit(rate=50, per=60)
def list_cross_chain_swaps(
    request: Request, user_address: str | None = None, status: str | None = None, limit: int = 100
) -> dict[str, Any]:
    """List persisted cross-chain swaps with optional filters."""
    # Clamp the client bound and push it into each chain query — the route
    # used to load every swap row on every chain then slice in Python (#1057).
    limit = max(1, min(limit, 500))
    bridge = _get_bridge()
    results: list[dict[str, Any]] = []
    seen: set[str] = set()  # a swap row is only stored on its source chain, but
    # dedupe anyway so multi-chain scans over a shared store can't repeat it
    for chain_id in bridge._known_chains():
        if not bridge._chain_db_ready(chain_id):
            continue
        try:
            with bridge._session_for(chain_id) as session:
                query = select(CrossChainSwap)
                if status:
                    query = query.where(CrossChainSwap.status == status)
                if user_address:
                    query = query.where(CrossChainSwap.user_address == user_address)
                # Stable order in SQL too: created_at ties (same-second
                # inserts) otherwise let the per-chain LIMIT pick a
                # different subset per call.
                query = query.order_by(col(CrossChainSwap.created_at).desc(), col(CrossChainSwap.swap_id).desc()).limit(limit)
                for record in session.exec(query).all():
                    if record.swap_id in seen:
                        continue
                    seen.add(record.swap_id)
                    # #4689: same ledger-backed overlay as the detail view —
                    # a swap the status endpoint calls completed must not
                    # list as pending here.
                    results.append(_swap_status_payload(record, bridge, read_ledger=True))
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as exc:
            _logger.warning("swap list: chain %s query failed: %s", chain_id, exc)
            continue
    # swap_id is the tiebreaker so same-created_at rows keep a stable order.
    results.sort(key=lambda s: (s.get("created_at") or "", s.get("swap_id") or ""), reverse=True)
    if status:
        results = [s for s in results if s.get("status") == status]
    return {"swaps": results[:limit], "count": len(results[:limit])}


@router.post("/cross-chain/bridge", summary="Create cross-chain bridge transaction")
@rate_limit(rate=20, per=60)
def create_cross_chain_bridge(request: Request, bridge_data: dict[str, Any]) -> dict[str, Any]:
    """Create a cross-chain bridge transfer: a signed real bridge lock.

    ``amount`` is integer compute-units. The returned ``bridge_id`` is the
    transfer id, which is also the real source-chain transaction hash of the
    ``BRIDGE_LOCK`` transaction.
    """
    source_chain = bridge_data.get("source_chain")
    target_chain = bridge_data.get("target_chain")
    token = bridge_data.get("token") or bridge_data.get("asset") or "native"
    sender = bridge_data.get("sender") or bridge_data.get("user_address")
    recipient = bridge_data.get("recipient") or bridge_data.get("recipient_address")
    signature = bridge_data.get("signature")

    if not all([source_chain, target_chain, token, sender, recipient]):
        raise HTTPException(
            status_code=400,
            detail="source_chain, target_chain, token, sender and recipient are required",
        )
    if source_chain == target_chain:
        raise HTTPException(status_code=400, detail="Source and target chains must be different")
    amount_units = _require_amount_units(bridge_data.get("amount"))

    sign_data = {
        "source_chain": source_chain,
        "target_chain": target_chain,
        "sender": sender,
        "recipient": recipient,
        "amount": amount_units,
        "asset": token,
    }
    transfer = _lock_transfer(
        request_data=bridge_data,
        sign_data=sign_data,
        source_chain=cast(str, source_chain),
        target_chain=cast(str, target_chain),
        sender=cast(str, sender),
        recipient=cast(str, recipient),
        amount_units=amount_units,
        asset=str(token),
        signature=str(signature) if signature else "",
    )
    bridge = _get_bridge()
    fee_units = amount_units * getattr(bridge, "BRIDGE_FEE_BASIS_POINTS", 10) // 10000
    release_available, release_reason = bridge.release_availability(str(source_chain), str(target_chain))
    return {
        "success": True,
        "bridge_id": transfer.transfer_id,
        "transfer_id": transfer.transfer_id,
        "source_chain": source_chain,
        "target_chain": target_chain,
        "token": token,
        "amount": str(Decimal(amount_units) / Decimal(36_000_000)),
        "amount_units": amount_units,
        "bridge_fee": str(Decimal(fee_units) / Decimal(36_000_000)),
        "fee_units": fee_units,
        "sender": sender,
        "recipient_address": recipient,
        "status": transfer.status.value,
        "source_tx_hash": transfer.source_tx_hash,
        "target_tx_hash": None,
        "release_available": release_available,
        "release_note": release_reason,
        "created_at": (transfer.lock_time or datetime.now(UTC)).isoformat(),
        "completed_at": None,
    }


@router.get("/cross-chain/bridge/{bridge_id}", summary="Get cross-chain bridge status")
@rate_limit(rate=100, per=60)
def get_cross_chain_bridge(request: Request, bridge_id: str) -> dict[str, Any]:
    """Return the real status of a cross-chain bridge transfer.

    ``bridge_id`` is the transfer id (identical to the source lock tx hash).
    """
    bridge = _get_bridge()
    transfer = _find_transfer(bridge, bridge_id)
    if transfer is not None:
        payload = _transfer_status_payload(_with_ledger_completion(transfer), bridge)
        payload["bridge_id"] = transfer.transfer_id
        payload["recipient_address"] = transfer.recipient
    else:
        # #4754: no local row — the shared ledger may still hold the status.
        row = bridge_ledger.fetch_transfer(bridge_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Bridge transfer not found: {bridge_id}")
        payload = _ledger_transfer_status_payload(row, bridge)
        payload["bridge_id"] = row.get("transfer_id") or bridge_id
        payload["recipient_address"] = row.get("recipient")
    payload["created_at"] = payload.pop("lock_time")
    payload["completed_at"] = payload.pop("confirm_time")
    return payload


@router.get("/cross-chain/pools", summary="Show cross-chain liquidity pools")
@rate_limit(rate=50, per=60)
def get_cross_chain_pools(request: Request) -> dict[str, Any]:
    """Return cross-chain liquidity pools.

    There is no cross-chain AMM — swaps settle through fixed-rate bridge
    transfers, so this honestly reports an empty pool set.
    """
    return {
        "pools": [],
        "detail": "No cross-chain liquidity pools exist; swaps settle through fixed-rate bridge locks",
    }


def _move_stat_bucket(stats: dict[str, dict[str, Any]], stored: str, effective: str, count: int, volume: int) -> None:
    """Recount one row from its stored-status bucket into the effective one."""
    if stored == effective:
        return
    src = stats.get(stored)
    if src is not None:
        src["count"] -= count
        src["volume"] -= volume
    dst = stats.setdefault(effective, {"status": effective, "count": 0, "volume": 0})
    dst["count"] += count
    dst["volume"] += volume


def _apply_ledger_status_corrections(
    bridge: Any,
    swap_stats: dict[str, dict[str, Any]],
    bridge_stats: dict[str, dict[str, Any]],
    pending_swaps: list[tuple[Any, ...]],
    pending_transfers: list[tuple[Any, ...]],
) -> None:
    """#4689: recount non-terminal rows the shared ledger reports completed.

    The stats aggregates group by the stored ``status`` column, which stays
    stale until something persists a terminal state — the detail views mask
    that with the ledger overlay, so stats disagreed with them. Re-resolve
    each non-terminal row through the same overlay and move its count and
    volume between buckets. View-layer only: nothing is written back.
    """
    for _swap_id, transfer_id, chain_id, stored_status, amount_units in pending_swaps:
        try:
            transfer = bridge.get_transfer(transfer_id, chain_id=chain_id)
            if transfer is None:
                continue
            if stored_status not in _TERMINAL_STATES:
                transfer = _with_ledger_completion(transfer)
            _move_stat_bucket(swap_stats, stored_status, transfer.status.value, 1, int(amount_units))
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as exc:
            _logger.debug("stats correction: swap %s skipped: %s", _swap_id, exc)
    for transfer_id, stored_status, amount in pending_transfers:
        try:
            transfer = _find_transfer(bridge, transfer_id)
            if transfer is None:
                continue
            effective = _with_ledger_completion(transfer).status.value
            _move_stat_bucket(bridge_stats, stored_status, effective, 1, int(amount))
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as exc:
            _logger.debug("stats correction: transfer %s skipped: %s", transfer_id, exc)
    for stats in (swap_stats, bridge_stats):
        for status in [s for s, entry in stats.items() if entry["count"] <= 0]:
            del stats[status]


@router.get("/cross-chain/stats", summary="Show cross-chain trading statistics")
@rate_limit(rate=50, per=60)
def get_cross_chain_stats(request: Request) -> dict[str, Any]:
    """Return aggregate statistics computed from real persisted records."""
    bridge = _get_bridge()
    swap_stats: dict[str, dict[str, Any]] = {}
    bridge_stats: dict[str, dict[str, Any]] = {}
    total_volume_units = 0
    # Aggregate in SQL per chain store instead of hydrating every swap and
    # transfer row on every known chain per request (#1514). The old
    # seen_swaps/seen_transfers dedupe only ever fired when several chain ids
    # resolved to the same physical DB (the single-engine session-factory
    # fallback); keying on the session bind URL reproduces that exactly —
    # one aggregate pass per distinct store, never per chain id.
    seen_stores: set[str] = set()
    # #4689: the SQL aggregates below read stored status only, so a swap or
    # transfer the shared ledger reports completed still counts pending.
    # Collect the non-terminal rows per store and re-resolve them through
    # the same ledger overlay the detail views use — a presentation fix,
    # no local writes.
    pending_swaps: list[tuple[Any, ...]] = []
    pending_transfers: list[tuple[Any, ...]] = []
    for chain_id in bridge._known_chains():
        if not bridge._chain_db_ready(chain_id):
            continue
        try:
            with bridge._session_for(chain_id) as session:
                store_key = str(session.get_bind().url)
                if store_key in seen_stores:
                    continue
                seen_stores.add(store_key)
                for status, count, volume in session.exec(
                    select(
                        CrossChainSwap.status,
                        func.count(),
                        func.coalesce(func.sum(CrossChainSwap.amount_units), 0),
                    ).group_by(CrossChainSwap.status)
                ).all():
                    entry = swap_stats.setdefault(status, {"status": status, "count": 0, "volume": 0})
                    entry["count"] += int(count)
                    entry["volume"] += int(volume)
                    total_volume_units += int(volume)
                for status, count, volume in session.exec(
                    select(
                        CrossChainTransfer.status,
                        func.count(),
                        func.coalesce(func.sum(CrossChainTransfer.amount), 0),
                    ).group_by(CrossChainTransfer.status)
                ).all():
                    entry = bridge_stats.setdefault(status, {"status": status, "count": 0, "volume": 0})
                    entry["count"] += int(count)
                    entry["volume"] += int(volume)
                for record in session.exec(
                    select(CrossChainSwap).where(col(CrossChainSwap.status).not_in(_TERMINAL_STATES))
                ).all():
                    pending_swaps.append(
                        (record.swap_id, record.transfer_id, record.chain_id, record.status, record.amount_units)
                    )
                for record in session.exec(
                    select(CrossChainTransfer).where(col(CrossChainTransfer.status).not_in(_TERMINAL_STATES))
                ).all():
                    pending_transfers.append((record.transfer_id, record.status, record.amount))
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as exc:
            _logger.warning("bridge stats: chain %s query failed: %s", chain_id, exc)
            continue
    _apply_ledger_status_corrections(bridge, swap_stats, bridge_stats, pending_swaps, pending_transfers)
    return {
        "total_volume": str(Decimal(total_volume_units) / Decimal(36_000_000)),
        "total_volume_units": total_volume_units,
        "supported_chains": get_supported_chains(),
        "bridge_supported_chains": _bridge_supported_targets(),
        "release_enabled": getattr(settings, "bridge_release_enabled", False),
        "relayer_enabled": getattr(settings, "bridge_relayer_enabled", True),
        "timestamp": datetime.now(UTC).isoformat(),
        "swap_stats": list(swap_stats.values()),
        "bridge_stats": list(bridge_stats.values()),
    }
