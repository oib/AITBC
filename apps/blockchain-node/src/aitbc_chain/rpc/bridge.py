"""
Bridge-related RPC endpoints.
"""

from typing import Any, cast

from fastapi import HTTPException, Request

from aitbc.rate_limiting import rate_limit

from ..chain_isolation_metrics import metric_chain_label
from ..config import settings
from ..database import ChainDbMissingError, ForeignChainDbError
from ..logger import get_logger
from ..metrics import (
    bridge_initialized,
    bridge_pending_transfers,
    bridge_release_enabled,
    bridge_total_locked_amount,
)
from .utils import (
    apply_replay_guard_fields,
    check_signed_request_freshness,
    get_chain_id,
    record_guard_outcome,
    require_admin_signature,
    verify_request_signature,
)

_logger = get_logger(__name__)


def _chain_not_served(chain_id: str | None) -> HTTPException:
    """404 for an allow-listed chain id this node has no store for (#2452).

    ``session_scope`` raises ChainDbMissingError/ForeignChainDbError for a
    chain the node doesn't serve; without this mapping the generic
    ``except Exception`` below turned it into an opaque 500.
    """
    return HTTPException(status_code=404, detail=f"chain {chain_id or 'default'} is not served by this node")


def _confirm_target_chain_hint(confirm_data: dict[str, Any], bridge: Any) -> str | None:
    """Name the chain store ``confirm_transfer`` failed to open (#4744).

    The target chain is resolved inside ``confirm_transfer`` — the proof's
    ``target_chain`` field first, then the local transfer record — so the
    handler mirrors just enough of that resolution to keep the 404 detail
    honest when the store is missing.
    """
    proof = confirm_data.get("proof")
    if isinstance(proof, dict):
        target_chain = proof.get("target_chain")
        if target_chain:
            return cast(str, target_chain)
    try:
        record = bridge.get_transfer(confirm_data.get("transfer_id"))
    except Exception:  # noqa: BLE001
        return None
    return getattr(record, "target_chain", None) if record is not None else None


def _update_bridge_metrics(bridge: Any) -> None:
    """Set Prometheus bridge health gauges from the live bridge state."""
    if bridge is None:
        bridge_initialized.labels(chain_id=settings.chain_id).set(0)
        return
    bridge_initialized.labels(chain_id=settings.chain_id).set(1)
    bridge_release_enabled.labels(chain_id=settings.chain_id).set(
        1 if getattr(settings, "bridge_release_enabled", False) else 0
    )
    pending = bridge.list_pending_transfers()
    # MEM-METRICS-CHAINID-1 (#3906): transfer/balance chain ids come from DB
    # rows that /bridge-ledger/register accepts verbatim — bucket to the
    # configured chain sets up front so "other" aggregates correctly.
    pending_by_chain: dict[str, int] = {}
    for transfer in pending:
        source = getattr(transfer, "source_chain", settings.chain_id) or settings.chain_id
        bucketed = metric_chain_label(source)
        pending_by_chain[bucketed] = pending_by_chain.get(bucketed, 0) + 1
    for chain_id, count in pending_by_chain.items():
        bridge_pending_transfers.labels(chain_id=chain_id).set(count)
    balances: dict[str, int] = {}
    for chain_id, amount in bridge.get_bridge_balance().items():
        bucketed = metric_chain_label(chain_id)
        balances[bucketed] = balances.get(bucketed, 0) + int(amount)
    for chain_id, amount in balances.items():
        bridge_total_locked_amount.labels(chain_id=chain_id, token="default").set(amount)
    # Ensure every observed chain has both gauges set, defaulting to 0.
    all_chains = set(pending_by_chain) | set(balances)
    all_chains.add(settings.chain_id)
    for chain_id in all_chains:
        bridge_pending_transfers.labels(chain_id=chain_id).set(pending_by_chain.get(chain_id, 0))
        bridge_total_locked_amount.labels(chain_id=chain_id, token="default").set(int(balances.get(chain_id, 0)))


def _require_release_enabled() -> None:
    """503 unless the release path is armed with its production-safety guard."""
    if not getattr(settings, "bridge_release_enabled", False):
        raise HTTPException(
            status_code=503,
            detail="Bridge release path disabled (bridge_release_enabled=false). "
            "Set bridge_release_enabled to use confirm; escrow_enabled alone does not open it.",
        )


def _check_lock_freshness(sender: str, sign_data: dict[str, Any]) -> None:
    """Replay guard for new-form bridge lock signatures — shared plumbing in
    ``rpc.utils`` (SEC-REPLAY-1/-2), nonce keyed ``bridge-lock:<sender>:<nonce>``
    so lock nonces cannot collide with admin or cross-chain nonces."""
    check_signed_request_freshness(sign_data, nonce_key=f"bridge-lock:{sender.lower()}:{sign_data.get('nonce')}")


def _verify_lock_signature(
    lock_data: dict[str, Any],
    *,
    source_chain: str,
    target_chain: Any,
    sender: Any,
    recipient: Any,
    amount: Any,
    asset: str,
) -> None:
    """Verify the sender's signature over the lock body, including the
    replay guard when the signed dict carries issued_at + nonce."""
    signature = lock_data.get("signature")
    if not signature:
        raise HTTPException(status_code=403, detail="Signature required for bridge lock")
    sign_data = {
        "source_chain": source_chain,
        "target_chain": target_chain,
        "sender": sender,
        "recipient": recipient,
        "amount": amount,
        "asset": asset,
    }
    sign_data, replay_guarded = apply_replay_guard_fields(
        lock_data,
        sign_data,
        require_guard=getattr(settings, "bridge_lock_require_replay_guard", False),
        label="Bridge locks",
        endpoint="bridge_lock",
    )
    if not verify_request_signature(cast(str, sender), signature, sign_data):
        raise HTTPException(status_code=403, detail="Invalid sender signature")
    if replay_guarded:
        _check_lock_freshness(cast(str, sender), sign_data)
    record_guard_outcome("bridge_lock", guarded=replay_guarded)


@rate_limit(rate=20, per=60)
def bridge_lock(request: Request, lock_data: dict[str, Any]) -> dict[str, Any]:
    """
    Initiate a cross-chain bridge transfer by locking funds.

    This is step 1 of the atomic bridge:
    1. Lock funds on source chain (this endpoint)
    2. Generate proof
    3. Confirm on target chain
    """
    # Pause fence — mirrors bridge_confirm's release fence: a service-level
    # refusal decided before any auth or bridge work. Refund, status and
    # confirm paths are deliberately untouched so in-flight transfers stay
    # refundable/releasable while locks are paused.
    if getattr(settings, "bridge_locks_paused", False):
        from ..cross_chain.bridge_types import BRIDGE_LOCKS_PAUSED_DETAIL

        raise HTTPException(status_code=503, detail=BRIDGE_LOCKS_PAUSED_DETAIL)
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        source_chain = lock_data.get("source_chain", get_chain_id(None))
        target_chain = lock_data.get("target_chain")
        sender = lock_data.get("sender")
        recipient = lock_data.get("recipient")
        amount = lock_data.get("amount", 0)
        asset = lock_data.get("asset", "native")
        if not all([target_chain, sender, recipient]):
            raise HTTPException(status_code=400, detail="Missing required fields: target_chain, sender, recipient")
        if amount <= 0:
            raise HTTPException(status_code=400, detail="Amount must be positive")

        # Bug 7: Verify sender signature before locking funds
        _verify_lock_signature(
            lock_data,
            source_chain=source_chain,
            target_chain=target_chain,
            sender=sender,
            recipient=recipient,
            amount=amount,
            asset=asset,
        )

        transfer = bridge.initiate_transfer(
            source_chain=source_chain,
            target_chain=cast(str, target_chain),
            sender=cast(str, sender).lower(),
            recipient=cast(str, recipient).lower(),
            amount=amount,
            asset=asset,
        )
        release_available, release_reason = bridge.release_availability(str(source_chain), str(target_chain))
        return {
            "success": True,
            "transfer_id": transfer.transfer_id,
            "status": transfer.status.value,
            "source_chain": source_chain,
            "target_chain": target_chain,
            "sender": sender,
            "recipient": recipient,
            "amount": amount,
            "fee": amount * 10 // 10000,
            "lock_time": transfer.lock_time.isoformat() if transfer.lock_time else None,
            "release_available": release_available,
            "release_note": release_reason,
            "message": (release_reason if release_reason else "Funds locked successfully. Use /bridge/confirm to complete."),
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(lock_data.get("source_chain")) from e
    except Exception as e:
        _logger.error("Bridge lock failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=20, per=60)
def bridge_confirm(request: Request, confirm_data: dict[str, Any]) -> dict[str, Any]:
    """
    Confirm a cross-chain bridge transfer and release funds.

    This is step 2 of the atomic bridge:
    1. Validate proof of lock
    2. Release funds on target chain
    3. Mark transfer as complete

    Bug 3 (v0.7.2 verification complete): the release path now uses full
    cryptographic proof verification — Merkle proofs against stored block
    headers, block header signature verification against the v0.7.1
    validator set, finality tracking, and multi-sig threshold signatures.
    The confirm path is enabled only when ``bridge_release_enabled`` is True
    (F2): that flag is what arms the production-safety guard in
    ``cross_chain/bridge.py`` (multisig, required Merkle proofs, signed
    headers, admin-signed header ingestion). ``escrow_enabled`` alone no
    longer opens it.
    """
    # Fence check must happen BEFORE signature verification to allow testing
    # with invalid signatures when the fence is disabled
    _require_release_enabled()
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        transfer_id = confirm_data.get("transfer_id")
        proof = confirm_data.get("proof")
        if not transfer_id or not proof:
            raise HTTPException(status_code=400, detail="Missing required fields: transfer_id, proof")

        # Bug 7: Verify confirmer signature
        confirmer = confirm_data.get("confirmer") or confirm_data.get("recipient")
        signature = confirm_data.get("signature")
        if not confirmer or not signature:
            raise HTTPException(status_code=403, detail="Confirmer address and signature required")
        sign_data = {"transfer_id": transfer_id, "confirmer": confirmer}
        if not verify_request_signature(confirmer, signature, sign_data):
            raise HTTPException(status_code=403, detail="Invalid confirmer signature")

        transfer = bridge.confirm_transfer(transfer_id, proof)
        return {
            "success": True,
            "transfer_id": transfer.transfer_id,
            "status": transfer.status.value,
            "source_chain": transfer.source_chain,
            "target_chain": transfer.target_chain,
            "sender": transfer.sender,
            "recipient": transfer.recipient,
            "amount": transfer.amount,
            "target_tx_hash": transfer.target_tx_hash,
            "confirm_time": transfer.confirm_time.isoformat() if transfer.confirm_time else None,
            "message": "Cross-chain transfer completed successfully",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(_confirm_target_chain_hint(confirm_data, bridge)) from e
    except Exception as e:
        _logger.error("Bridge confirm failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_bridge_transfer(request: Request, transfer_id: str) -> dict[str, Any]:
    """Get the status of a cross-chain transfer"""
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        transfer = bridge.get_transfer(transfer_id)
        if not transfer:
            # #4754: store-less follower — the shared ledger may still hold
            # the row even though no local chain store does.
            from ..cross_chain import bridge_ledger

            row = bridge_ledger.fetch_transfer(transfer_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"Transfer {transfer_id} not found")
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
                "source_tx_hash": row.get("source_tx_hash"),
                "target_tx_hash": row.get("target_tx_hash"),
                "lock_time": row.get("lock_time"),
                "confirm_time": row.get("confirm_time"),
            }
        # #4954: the local row is a write-through cache — a release relayed
        # and completed elsewhere leaves this node's copy pending. Overlay
        # the shared ledger's terminal state for the read, the same rule
        # /cross-chain/bridge/{id} already applies; `bridge ledger
        # reconcile` repairs the stored row.
        from .routers.cross_chain import _with_ledger_completion

        transfer = _with_ledger_completion(transfer)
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
        }
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Get bridge transfer failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_bridge_release(request: Request, transfer_id: str, chain_id: str | None = None) -> dict[str, Any]:
    """Authoritative release evidence for a transfer (#2503).

    Unlike ``/bridge/transfer/{id}`` — which 404s when the node holds no
    ``cross_chain_transfer`` row — this answers from the sealed
    ``BRIDGE_RELEASE`` index too, so a target chain that released a
    hub-originated transfer without a local row still reports
    ``released:true``. Always 200 with a definitive ``released`` flag while
    the bridge is up and the chain store is readable; store-not-ready and
    store/DB failures surface as 503/500 so remote callers keep their
    fail-closed ``unreachable`` verdict — "no store here" is unknown, never
    "no release" (#2510).
    """
    from ..cross_chain.bridge import get_cross_chain_bridge
    from ..cross_chain.bridge_transfer_reconcile import ChainStoreUnavailableError

    bridge = get_cross_chain_bridge()
    if not bridge:
        raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
    try:
        return bridge.release_evidence(transfer_id, chain_id=chain_id)
    except ChainStoreUnavailableError as e:
        raise HTTPException(status_code=503, detail="chain store not ready") from e
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Get bridge release evidence failed: %s", e)
        _logger.exception("Unhandled exception")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_bridge_proof(
    request: Request,
    transfer_id: str,
    source_chain: str | None = None,
    block_height: int | None = None,
    block_hash: str | None = None,
) -> dict[str, Any]:
    """Build a Merkle proof of a locked cross-chain transfer.

    The returned proof is unsigned. The caller must add ``proposer_signature``
    and/or ``validator_signatures`` before submitting it to ``/bridge/confirm``.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        source_chain = source_chain or get_chain_id(None)
        try:
            proof = bridge.build_proof(
                transfer_id,
                source_chain=source_chain,
                block_height=block_height or 1,
                block_hash=block_hash or ("0x" + "00" * 32),
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return {"success": True, "transfer_id": transfer_id, "proof": proof}
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(source_chain) from e
    except Exception as e:
        _logger.error("Get bridge proof failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=50, per=60)
def list_pending_transfers(request: Request, chain_id: str | None = None) -> list[dict[str, Any]]:
    """List all pending cross-chain transfers"""
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        chain_id = get_chain_id(chain_id)
        transfers = bridge.list_pending_transfers(chain_id)
        return [
            {
                "transfer_id": t.transfer_id,
                "source_chain": t.source_chain,
                "target_chain": t.target_chain,
                "sender": t.sender,
                "recipient": t.recipient,
                "amount": t.amount,
                "status": t.status.value,
                "lock_time": t.lock_time.isoformat() if t.lock_time else None,
            }
            for t in transfers
        ]
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(chain_id) from e
    except Exception as e:
        _logger.error("List pending transfers failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


_BRIDGE_TRANSFER_STATUSES = frozenset({"pending", "locked", "confirmed", "completed", "failed", "refunded", "refunding"})


def _parse_transfer_cursor(cursor: str | None) -> tuple[Any, str] | None:
    """``<lock_time iso|->|<transfer_id>`` — ``-`` encodes NULL lock_time.

    DESC ordering puts NULL lock_times last, so the predicate differs by
    which side of the NULL boundary the cursor sits on (see
    ``_transfers_after``).
    """
    from ..keyset import cursor_dt, parse_or_400

    parts = parse_or_400(
        cursor,
        2,
        what="'<lock_time>|<transfer_id>'",
        detail="invalid cursor (want '<lock_time>|<transfer_id>' from a previous next_cursor)",
    )
    if parts is None:
        return None
    try:
        lock_time = None if parts[0] == "-" else cursor_dt(parts[0])
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail="invalid cursor (want '<lock_time>|<transfer_id>' from a previous next_cursor)"
        ) from e
    return lock_time, parts[1]


def _transfers_after(lock_time: Any, transfer_id: str) -> Any:
    """Keyset predicate for ``ORDER BY lock_time DESC, transfer_id DESC``.

    SQLite sorts NULLs smallest, so in DESC order every NULL ``lock_time``
    trails all non-NULL rows (ties inside the NULL group still order by
    ``transfer_id``). A cursor on a non-NULL row therefore admits the whole
    NULL tail; a cursor inside the NULL group admits only later NULL rows.
    """
    from sqlalchemy import and_, or_
    from sqlmodel import col

    from ..base_models import CrossChainTransfer

    lt = col(CrossChainTransfer.lock_time)
    tid = col(CrossChainTransfer.transfer_id)
    if lock_time is None:
        return and_(lt.is_(None), tid < transfer_id)
    return or_(
        lt < lock_time,
        and_(lt == lock_time, tid < transfer_id),
        lt.is_(None),
    )


def _transfer_cursor(t: Any) -> str:
    lock = t.lock_time.isoformat() if t.lock_time is not None else "-"
    return f"{lock}|{t.transfer_id}"


@rate_limit(rate=50, per=60)
def list_bridge_transfers(
    request: Request,
    chain_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List bridge transfers recorded on this chain — all lifecycle states.

    Unlike ``/bridge/pending`` (in-memory, pending only), this reads the
    persisted ``cross_chain_transfer`` table so public explorers can show
    transfer history. Everything returned here is already visible through
    the public transaction explorer, so no gating is needed.

    ``cursor`` takes a previous ``next_cursor`` and pages by keyset over
    ``(lock_time, transfer_id)`` — immune to rows inserted between calls.
    """
    try:
        from sqlmodel import col, func, select

        from ..base_models import CrossChainTransfer
        from ..database import session_scope

        if status and status not in _BRIDGE_TRANSFER_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid status '{status}' (allowed: {sorted(_BRIDGE_TRANSFER_STATUSES)})",
            )
        keyset = _parse_transfer_cursor(cursor)
        chain_id = get_chain_id(chain_id)
        limit = max(1, min(limit, 200))
        offset = max(0, offset)
        with session_scope(chain_id) as session:
            stmt = select(CrossChainTransfer)
            count_stmt = select(func.count()).select_from(CrossChainTransfer)
            if status:
                stmt = stmt.where(CrossChainTransfer.status == status)
                count_stmt = count_stmt.where(CrossChainTransfer.status == status)
            if keyset is not None:
                stmt = stmt.where(_transfers_after(*keyset))
            total = session.exec(count_stmt).one()
            # transfer_id tiebreaker: lock_time is nullable and ties are
            # common, so a bare lock_time ordering made offset pages
            # nondeterministic. One extra row proves whether a next page
            # exists before next_cursor is emitted.
            rows = session.exec(
                stmt.order_by(col(CrossChainTransfer.lock_time).desc(), col(CrossChainTransfer.transfer_id).desc())
                .limit(limit + 1)
                .offset(offset)
            ).all()
        next_cursor = _transfer_cursor(rows[limit - 1]) if len(rows) > limit else None
        rows = rows[:limit]
        transfers = [
            {
                "transfer_id": t.transfer_id,
                "source_chain": t.source_chain,
                "target_chain": t.target_chain,
                "sender": t.sender,
                "recipient": t.recipient,
                "amount": t.amount,
                "release_amount": t.release_amount,
                "asset": t.asset,
                "status": t.status,
                "source_tx_hash": t.source_tx_hash,
                "target_tx_hash": t.target_tx_hash,
                "lock_time": t.lock_time.isoformat() if t.lock_time else None,
                "confirm_time": t.confirm_time.isoformat() if t.confirm_time else None,
            }
            for t in rows
        ]
        return {
            "transfers": transfers,
            "count": len(transfers),
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_cursor": next_cursor,
        }
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(chain_id) from e
    except Exception as e:
        _logger.error("List bridge transfers failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=20, per=60)
def bridge_unlock(request: Request, unlock_data: dict[str, Any]) -> dict[str, Any]:
    """Refund/cancel a pending bridge transfer — return locked funds to sender.

    v0.7.0 §B2: Only transfers in 'pending' or 'locked' status can be refunded.
    The sender must sign the unlock request to authorize the refund.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        transfer_id = unlock_data.get("transfer_id")
        sender = unlock_data.get("sender")
        if not transfer_id or not sender:
            raise HTTPException(status_code=400, detail="Missing required fields: transfer_id, sender")

        # Verify sender signature
        signature = unlock_data.get("signature")
        if not signature:
            raise HTTPException(status_code=403, detail="Signature required for bridge unlock")
        sign_data = {"transfer_id": transfer_id, "sender": sender, "action": "unlock"}
        if not verify_request_signature(cast(str, sender), signature, sign_data):
            raise HTTPException(status_code=403, detail="Invalid sender signature")

        transfer = bridge.refund_transfer(transfer_id, cast(str, sender).lower())
        # #5008: a block-scoped refund moves the funds only when the credit
        # seals — report the submission truthfully instead of claiming the
        # refund completed; the legacy path already moved the balance.
        message = (
            "Bridge transfer refund submitted — funds return when the refund seals"
            if transfer.status.value == "refunding"
            else "Bridge transfer refunded successfully"
        )
        return {
            "success": True,
            "transfer_id": transfer.transfer_id,
            "status": transfer.status.value,
            "source_chain": transfer.source_chain,
            "sender": transfer.sender,
            "amount": transfer.amount,
            "message": message,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Bridge unlock failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_bridge_balance(request: Request, chain_id: str) -> dict[str, Any]:
    """Get the total locked balance for a chain (sum of pending/locked transfers)."""
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        balances = bridge.get_bridge_balance(chain_id)
        return {
            "success": True,
            "chain_id": chain_id,
            "locked_amount": balances.get(chain_id, 0),
            "balances": balances,
        }
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(chain_id) from e
    except Exception as e:
        _logger.error("Get bridge balance failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def bridge_health(request: Request) -> dict[str, Any]:
    """Get bridge health status — active transfers, pending count, configuration."""
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        _update_bridge_metrics(bridge)
        pending = bridge.list_pending_transfers()
        balances = bridge.get_bridge_balance()
        total_locked = sum(balances.values())
        return {
            "success": True,
            "status": "healthy",
            "bridge_initialized": True,
            "pending_transfer_count": len(pending),
            "total_locked_amount": total_locked,
            "balances_per_chain": balances,
            "release_enabled": getattr(settings, "bridge_release_enabled", False),
            "bridge_timeout": getattr(settings, "bridge_timeout", 300),
            "bridge_batch_size": getattr(settings, "bridge_batch_size", 10),
            "bridge_monitor_interval": getattr(settings, "bridge_monitor_interval", 60),
            "bridge_refund_delay_seconds": getattr(settings, "bridge_refund_delay_seconds", 0),
            "bridge_max_lock_amount": getattr(settings, "bridge_max_lock_amount", 0),
        }
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Bridge health check failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _validate_batch_confirmations(
    confirmations: list[Any],
) -> tuple[list[dict[str, Any]], list[tuple[int, dict[str, Any]]]]:
    """Per-item confirmer signature check — the same check the single-confirm
    route applies ({"transfer_id", "confirmer"}). The batch path must not be
    a weaker-auth door for the same operation; failures land as per-item
    results instead of rejecting the whole batch.

    Returns ``(output, to_confirm)`` — ``output`` is pre-seeded with per-item
    error results (and placeholders for admitted items), ``to_confirm`` maps
    each admitted item's output index to its confirmation dict.
    """
    output: list[dict[str, Any]] = []
    to_confirm: list[tuple[int, dict[str, Any]]] = []
    for c in confirmations:
        transfer_id = c.get("transfer_id")
        proof = c.get("proof")
        confirmer = c.get("confirmer") or c.get("recipient")
        signature = c.get("signature")
        if not transfer_id or not proof:
            output.append({"success": False, "error": "missing required fields: transfer_id, proof"})
            continue
        if not confirmer or not signature:
            output.append({"success": False, "error": "confirmer address and signature required"})
            continue
        sign_data = {"transfer_id": transfer_id, "confirmer": confirmer}
        if not verify_request_signature(confirmer, signature, sign_data):
            output.append({"success": False, "error": "invalid confirmer signature"})
            continue
        to_confirm.append((len(output), c))
        output.append({})
    return output, to_confirm


def _apply_batch_confirm_results(
    to_confirm: list[tuple[int, dict[str, Any]]],
    results: list[Any],
    output: list[dict[str, Any]],
) -> None:
    """Write bridge.batch_confirm results into the per-item output slots."""
    for (idx, _), r in zip(to_confirm, results, strict=True):
        if isinstance(r, dict):
            output[idx] = {"success": False, **r}
        else:
            output[idx] = {
                "success": True,
                "transfer_id": r.transfer_id,
                "status": r.status.value,
                "target_tx_hash": r.target_tx_hash,
                "confirm_time": r.confirm_time.isoformat() if r.confirm_time else None,
            }


@rate_limit(rate=20, per=60)
def bridge_batch_confirm(request: Request, batch_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Batch confirm multiple cross-chain transfers.

    Gated by ``bridge_release_enabled`` same as single confirm.
    """
    # Fence check must happen BEFORE signature verification to allow testing
    # with invalid signatures when the fence is disabled
    _require_release_enabled()
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        confirmations = batch_data.get("confirmations", [])
        if not confirmations:
            raise HTTPException(status_code=400, detail="Missing or empty 'confirmations' list")
        max_batch = getattr(settings, "bridge_batch_size", 10)
        if len(confirmations) > max_batch:
            raise HTTPException(status_code=400, detail=f"Batch size {len(confirmations)} exceeds maximum {max_batch}")

        output, to_confirm = _validate_batch_confirmations(confirmations)
        if to_confirm:
            results = bridge.batch_confirm([c for _, c in to_confirm])
            _apply_batch_confirm_results(to_confirm, results, output)
        return output
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Bridge batch confirm failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# ---------------------------------------------------------------------------
# v0.7.1: Validator set management + security status endpoints
# ---------------------------------------------------------------------------


@rate_limit(rate=20, per=60)
def register_validator(request: Request, reg_data: dict[str, Any]) -> dict[str, Any]:
    """Register a bridge validator for a chain (v0.7.1 §B5).

    The registration must be signed by the validator's private key to prove
    ownership of the address being registered. The signature covers the
    canonical JSON of {chain_id, address, public_key, action: "register"}.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        chain_id = reg_data.get("chain_id")
        address = reg_data.get("address")
        public_key = reg_data.get("public_key")
        signature = reg_data.get("signature")
        epoch = reg_data.get("epoch", 0)

        if not all([chain_id, address, public_key, signature]):
            raise HTTPException(
                status_code=400,
                detail="Missing required fields: chain_id, address, public_key, signature",
            )

        # Verify the signature proves ownership of the address
        sign_data = {"chain_id": chain_id, "address": address, "public_key": public_key, "action": "register"}
        if not verify_request_signature(cast(str, address), signature, sign_data):  # type: ignore[arg-type]
            raise HTTPException(status_code=403, detail="Invalid validator signature")

        # v0.10.16: Validator registration requires an authorized bridge admin
        # signature in addition to the validator's self-signature. Self-signing
        # alone is not sufficient authorization — and the check is unconditional:
        # gating it on bridge_release_enabled left the route open with the flag
        # unset (BRIDGE-ADMIN-GATE-DEFAULT-OPEN-1, #836).
        admin_address = reg_data.get("admin_address")
        admin_signature = reg_data.get("admin_signature")
        require_admin_signature(reg_data, admin_address, admin_signature)

        bridge.register_validator(
            chain_id=cast(str, chain_id),
            address=cast(str, address).lower(),
            public_key=cast(str, public_key),
            epoch=int(epoch),
        )
        return {
            "success": True,
            "status": "registered",
            "chain_id": chain_id,
            "address": address,
            "epoch": int(epoch),
            "message": "Validator registered successfully",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(reg_data.get("chain_id")) from e
    except Exception as e:
        _logger.error("Validator registration failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_validator_set(request: Request, chain_id: str) -> dict[str, Any]:
    """Get the validator set for a chain (v0.7.1 §B5).

    Optional query param ``epoch`` selects a specific epoch (defaults to current).
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")

        # Parse epoch from query params if provided (#2635): a non-integer
        # used to surface as a 500 via the generic handler; negative epochs
        # are meaningless. Both are client errors → 400.
        epoch_str = request.query_params.get("epoch")
        epoch: int | None = None
        if epoch_str:
            try:
                epoch = int(epoch_str)
            except ValueError:
                raise HTTPException(status_code=400, detail="epoch must be an integer") from None
            if epoch < 0:
                raise HTTPException(status_code=400, detail="epoch must be non-negative")

        vset = bridge.get_validator_set(chain_id, epoch)
        if vset is None:
            return {
                "success": True,
                "chain_id": chain_id,
                "epoch": 0,
                "threshold": getattr(settings, "bridge_multisig_threshold", 3),
                "total": 0,
                "validators": [],
                "message": "No validators registered for this chain",
            }
        return {
            "success": True,
            "chain_id": chain_id,
            "epoch": vset.epoch,
            "threshold": vset.threshold,
            "total": vset.total,
            "validators": [
                {
                    "address": v.address,
                    "public_key": v.public_key,
                    "is_active": v.is_active,
                    "registered_at": v.registered_at.isoformat() if v.registered_at else None,
                }
                for v in vset.validators
            ],
        }
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(chain_id) from e
    except Exception as e:
        _logger.error("Get validator set failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def bridge_security_status(request: Request) -> dict[str, Any]:
    """Get bridge security status (v0.7.1 §B5).

    Returns the multi-sig configuration, validator count, current epoch,
    block signature requirement, and release fence status.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        bridge_initialized_value = bridge is not None
        if bridge_initialized_value:
            bridge_initialized.labels(chain_id=settings.chain_id).set(1)
            bridge_release_enabled.labels(chain_id=settings.chain_id).set(
                1 if getattr(settings, "bridge_release_enabled", False) else 0
            )
        else:
            bridge_initialized.labels(chain_id=settings.chain_id).set(0)

        # Count validators across all chains
        validator_count = 0
        current_epoch = 0
        # #2634: must test the local flag — `bridge_initialized` is the
        # Prometheus gauge object, always truthy, so an uninitialised bridge
        # fell into bridge._session_factory() and answered 500.
        if bridge_initialized_value:
            from sqlmodel import select as _select

            from ..models import BridgeValidator

            with bridge._session_factory() as session:  # type: ignore[union-attr]
                # Get max epoch
                epochs = session.exec(_select(BridgeValidator.epoch)).all()
                current_epoch = max(epochs) if epochs else 0
                # Count only the latest epoch's active rows — earlier epochs keep
                # inert active rows that are no longer used for validator selection.
                validator_count = len(
                    session.exec(
                        _select(BridgeValidator).where(
                            BridgeValidator.is_active,
                            BridgeValidator.epoch == current_epoch,
                        )
                    ).all()
                )

        multisig_enabled = getattr(settings, "bridge_multisig_enabled", False)
        require_merkle = getattr(settings, "bridge_require_merkle_proof", False)
        release_enabled = getattr(settings, "bridge_release_enabled", False)
        verification_mode = getattr(settings, "bridge_verification_mode", "in_process")

        # The bridge is a trusted custodian unless both the release path is
        # explicitly unfenced and cryptographic proof requirements are enabled.
        trusted_custodian = not (release_enabled and require_merkle and multisig_enabled)

        return {
            "success": True,
            "multisig_enabled": multisig_enabled,
            "threshold": getattr(settings, "bridge_multisig_threshold", 3),
            # Two different sets that used to share confusingly similar names
            # (#2445): validators_configured is the env N the multisig math
            # expects; validator_count is the live attestor set — active
            # BridgeValidator rows of the latest epoch. They legitimately
            # differ when registrations outnumber the configured N.
            "validators_configured": getattr(settings, "bridge_multisig_validators", 5),
            "multisig_validators_configured": getattr(settings, "bridge_multisig_validators", 5),
            "validator_count": validator_count,
            "bridge_validators_active_latest_epoch": validator_count,
            "current_epoch": current_epoch,
            "block_signature_required": getattr(settings, "bridge_block_signature_required", True),
            "release_enabled": release_enabled,
            "require_merkle_proof": require_merkle,
            "verification_mode": verification_mode,
            "trusted_custodian": trusted_custodian,
            "bridge_initialized": bridge_initialized_value,
            "validator_set_grace_period": getattr(settings, "bridge_validator_set_grace_period", 7200),
        }
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Bridge security status failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# ---------------------------------------------------------------------------
# v0.7.2 §B4-B5: Block header storage + retrieval endpoints
# ---------------------------------------------------------------------------


@rate_limit(rate=20, per=60)
def store_block_header(request: Request, header_data: dict[str, Any]) -> dict[str, Any]:
    """Store a remote chain block header (v0.7.2 §B4).

    The header must include: chain_id, height, hash, proposer, state_root.
    Optional: parent_hash, signature, confirmation_count, finality_confirmed.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")

        required = ["chain_id", "height", "hash", "proposer", "state_root"]
        for field in required:
            if field not in header_data:
                raise HTTPException(status_code=400, detail=f"Missing required field: {field}")

        # v0.10.16: Remote block-header ingestion requires an authorized bridge
        # admin signature — unconditionally; with bridge_release_enabled unset
        # this used to store anything a caller posted (#836).
        admin_address = header_data.get("admin_address")
        admin_signature = header_data.get("admin_signature")
        require_admin_signature(header_data, admin_address, admin_signature)

        header = bridge.store_block_header(header_data)
        return {
            "success": True,
            "chain_id": header.chain_id,
            "height": header.height,
            "hash": header.hash,
            "finality_confirmed": header.finality_confirmed,
            "confirmation_count": header.confirmation_count,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(header_data.get("chain_id")) from e
    except Exception as e:
        _logger.error("Store block header failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=100, per=60)
def get_block_header(request: Request, chain_id: str, height: int) -> dict[str, Any]:
    """Get a stored block header with finality status (v0.7.2 §B5)."""
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")

        status = bridge.get_block_header_status(chain_id, height)
        if status is None:
            raise HTTPException(status_code=404, detail=f"No block header found for chain={chain_id} height={height}")
        return {"success": True, **status}
    except HTTPException:
        raise
    except (ChainDbMissingError, ForeignChainDbError) as e:
        raise _chain_not_served(chain_id) from e
    except Exception as e:
        _logger.error("Get block header failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# ---------------------------------------------------------------------------
# v0.7.2 §B7: Oracle status endpoint
# ---------------------------------------------------------------------------


@rate_limit(rate=100, per=60)
def bridge_oracle_status(request: Request) -> dict[str, Any]:
    """Get bridge oracle/verification status (v0.7.2 §B7).

    Reports: verification mode, finality config, block header counts,
    release fence status, multi-sig status.
    """
    try:
        from ..cross_chain.bridge import get_cross_chain_bridge

        bridge = get_cross_chain_bridge()
        if not bridge:
            raise HTTPException(status_code=503, detail="Cross-chain bridge not initialized")
        return bridge.get_oracle_status()
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Bridge oracle status failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
