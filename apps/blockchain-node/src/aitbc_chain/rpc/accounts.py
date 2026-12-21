"""
Account-related RPC endpoints.
"""

from decimal import Decimal
from typing import Any, cast

from fastapi import HTTPException, Request, status
from sqlalchemy import func
from sqlmodel import select

from aitbc.rate_limiting import rate_limit

from ..config import settings
from ..database import session_scope
from ..logger import get_logger
from ..aux_state import serialize_aux_rows
from ..base_models import ChainParameter, ChainParameterHistory
from ..models import Account, Block, Transaction
from .utils import get_chain_id, validate_chain_id
from aitbc.crypto.signature_recovery import canonical_address

_logger = get_logger(__name__)


@rate_limit(rate=200, per=60)
def get_account(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get account information"""
    chain_id = get_chain_id(chain_id)
    if not validate_chain_id(chain_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported chain_id: {chain_id}")
    evm_addr = canonical_address(address)
    if not evm_addr.startswith("0x"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid account address")
    with session_scope(chain_id) as session:
        account = session.exec(select(Account).where(Account.address == evm_addr).where(Account.chain_id == chain_id)).first()
        if not account:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
        result = {"address": account.address, "balance": account.balance, "nonce": account.nonce, "chain_id": account.chain_id}
        return result


@rate_limit(rate=200, per=60)
def get_account_alias(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """Get account information (alias endpoint)"""
    return cast(dict[str, Any], get_account(request, address, chain_id))


@rate_limit(rate=200, per=60)
def get_account_details(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """
    Get account details including balance and nonce.

    Args:
        address: The account address
        chain_id: Optional chain ID (defaults to node's chain)

    Returns:
        Account details or 404 if not found
    """
    chain_id = get_chain_id(chain_id)
    evm_addr = canonical_address(address)
    if not evm_addr.startswith("0x"):
        raise HTTPException(status_code=400, detail="Invalid account address")
    with session_scope(chain_id) as session:
        account = session.get(Account, (chain_id, evm_addr))
        if not account:
            raise HTTPException(status_code=404, detail=f"Account {evm_addr} not found on chain {chain_id}")
        result = {
            "success": True,
            "address": account.address,
            "chain_id": account.chain_id,
            "balance": account.balance,
            "nonce": account.nonce,
            "updated_at": account.updated_at.isoformat() if account.updated_at else None,
        }
        return result


@rate_limit(rate=100, per=60)
def create_account(request: Request, account_data: dict[str, Any]) -> dict[str, Any]:
    """
    Report the on-chain state of an account address, validating its form.

    This endpoint does not write to the account table. An Account row committed
    outside block processing is a row no block header accounts for: the full scan in
    compute_state_root_full then disagrees with the parent header and the proposer
    refuses to build. v0.25.5 removed the internal callers for that reason (see the
    notes in escrow_routes.py); the endpoint itself no longer writes one either.
    There is no account-registration transaction type to anchor a row in a block, and
    none is needed, because the state transition creates the account on the first
    credit (StateTransition._ensure_account).

    Args:
        account_data: Dictionary containing:
            - address: The account address/public key (hex string)
            - chain_id: Optional chain ID (defaults to node's chain)

    Returns:
        Dictionary with success status and account details. ``pending`` is set when
        the address is valid but not on chain yet.
    """
    chain_id = get_chain_id(account_data.get("chain_id"))
    address = account_data.get("address")
    if not address:
        raise HTTPException(status_code=400, detail="address is required")
    address = canonical_address(address)
    if not address.startswith("0x") or len(address) != 42:
        raise HTTPException(status_code=400, detail="address must be a valid 0x hex string")
    with session_scope(chain_id) as session:
        existing_account = session.get(Account, (chain_id, address))
        if existing_account:
            return {
                "success": True,
                "address": address,
                "chain_id": chain_id,
                "balance": existing_account.balance,
                "nonce": existing_account.nonce,
                "created": False,
                "pending": False,
                "message": "Account already exists",
            }

    return {
        "success": True,
        "address": address,
        "chain_id": chain_id,
        "balance": 0,
        "nonce": 0,
        "created": False,
        "pending": True,
        "message": "Address accepted; the on-chain account is created by the first transaction that credits it",
    }


@rate_limit(rate=100, per=60)
def get_balance_breakdown(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """
    Get detailed balance breakdown including:
    - Available balance
    - Staked amount
    - Bridge-locked amount
    - Total balance
    """
    try:
        from ..services.balance_tracker import get_balance_tracker

        tracker = get_balance_tracker()
        if not tracker:
            raise HTTPException(status_code=503, detail="Balance tracker not initialized")
        chain_id = get_chain_id(chain_id)
        try:
            canonical_address(address, strict=True)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid account address") from None
        address = address.lower().strip()
        breakdown = tracker.get_balance_breakdown(address, chain_id)
        return breakdown
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Failed to get balance breakdown: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@rate_limit(rate=20, per=60)
def reconcile_balance(request: Request, address: str, chain_id: str | None = None) -> dict[str, Any]:
    """
    Reconcile account balance against all recorded operations.

    Verifies that current balance matches expected balance
    based on all transactions, stakes, and bridge operations.
    """
    try:
        from ..services.balance_tracker import get_balance_tracker

        tracker = get_balance_tracker()
        if not tracker:
            raise HTTPException(status_code=503, detail="Balance tracker not initialized")
        chain_id = get_chain_id(chain_id)
        try:
            canonical_address(address, strict=True)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid account address") from None
        address = address.lower().strip()
        result = tracker.reconcile_balance(address, chain_id)
        return result
    except HTTPException:
        raise
    except Exception as e:
        _logger.error("Balance reconciliation failed: %s", e)
        _logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def get_state_snapshot(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Return all accounts for a chain — used by followers to sync state.

    Returns the full account set (address, balance, nonce) so followers
    can reconcile their local state with the hub's state root.

    This endpoint is inherently O(chain size): the response IS the full
    account set, and the state root is a pure-Python Merkle Patricia Trie
    rebuild. #3836 bounded what could be bounded without changing the
    contract — accounts are read as bare ``(address, balance, nonce)``
    column tuples instead of ORM entities (no session identity-map
    retention of every Account), the root is computed by
    ``StateManager.compute_state_root_rows`` directly over those tuples
    (no intermediate ``dict[str, Account]``), and aux serialization is
    capped at ``sync_aux_max_rows`` per table. Aux truncation refuses the
    snapshot outright (503): the follower's ingest bound
    (``upsert_aux_rows(max_rows_per_table=same cap)``) would reject an
    over-cap payload anyway, and shipping a *partial* aux table would
    silently diverge follower-local stake/bond reads. A chain whose aux
    tables exceed the cap needs chunked aux sync — a redesign, not a
    bigger limit.
    """
    chain_id = get_chain_id(chain_id)
    with session_scope(chain_id) as session:
        from ..state.merkle_patricia_trie import StateManager

        state_manager = StateManager()
        # Column-only select: ORM entities would pin every Account in the
        # session identity map on top of the response payload and the trie.
        # ORDER BY keeps the dump deterministic for diffing consumers.
        account_rows: list[tuple[Any, Any, Any]] = [
            (row[0], row[1], row[2])
            for row in session.exec(
                select(Account.address, Account.balance, Account.nonce)
                .where(Account.chain_id == chain_id)
                .order_by(Account.address)
            ).all()
        ]
        state_root = state_manager.compute_state_root_rows(account_rows)
        accounts_payload = [
            {"address": address, "balance": balance, "nonce": nonce} for address, balance, nonce in account_rows
        ]
        del account_rows
        # Chain parameters are consensus-relevant state (governance_executors,
        # bond_slash_authority) but sit outside the account state root — ship
        # them alongside the snapshot or followers silently diverge.
        parameters = session.exec(select(ChainParameter).where(ChainParameter.chain_id == chain_id)).all()
        parameter_history = session.exec(select(ChainParameterHistory).where(ChainParameterHistory.chain_id == chain_id)).all()
        # Side-effect tables (stake/bond/governance_*) are written by RPC and
        # tx paths but sit outside the account state root — the snapshot
        # carries them all or follower-local reads silently diverge. The row
        # cap matches the follower ingest bound: over-cap aux cannot sync
        # anyway, so refuse before materializing it.
        aux = serialize_aux_rows(session, chain_id, max_rows=settings.sync_aux_max_rows)
        if aux["truncated"]:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "auxiliary state tables exceed sync_aux_max_rows — snapshot cannot be served within follower ingest bounds"
                ),
            )
        return {
            "chain_id": chain_id,
            "account_count": len(accounts_payload),
            "state_root": f"0x{state_root.hex()}",
            "chain_parameters": [
                {
                    "parameter": p.parameter,
                    "value": p.value,
                    "proposal_id": p.proposal_id,
                    "applied_height": p.applied_height,
                }
                for p in parameters
            ],
            # Full version history: height-scoped resolvers need every past
            # value, not just the current row, to validate replayed blocks.
            "chain_parameter_history": [
                {
                    "parameter": h.parameter,
                    "value": h.value,
                    "proposal_id": h.proposal_id,
                    "applied_height": h.applied_height,
                }
                for h in parameter_history
            ],
            "aux_state": aux["tables"],
            "accounts": accounts_payload,
        }


def _parse_accounts_cursor(cursor: str | None) -> str | None:
    """Validate the ``address`` keyset cursor for ``list_accounts`` (#1717)."""
    if cursor is None or cursor == "":
        return None
    if len(cursor) > 256 or any(c.isspace() or c == "|" for c in cursor):
        raise HTTPException(status_code=400, detail="invalid cursor (want an account address from a previous next_cursor)")
    return cursor


@rate_limit(rate=10, per=60)
def list_accounts(
    request: Request,
    chain_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List accounts on the blockchain.

    ``cursor`` takes a previous ``next_cursor`` and pages by keyset
    (``address > cursor``) instead of OFFSET, so rows inserted or deleted
    between calls cannot shift the window. ``offset`` still composes on
    top of the cursor position, matching the messaging endpoints.
    """
    # Clamp client bounds: negative/uncapped limit or offset used to return
    # every account in one response (#1057).
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    after = _parse_accounts_cursor(cursor)
    chain_id = get_chain_id(chain_id)
    with session_scope(chain_id) as session:
        # Stable order: without ORDER BY SQLite may return rows in any order,
        # so offset pages could skip or repeat accounts between calls.
        stmt = select(Account).where(Account.chain_id == chain_id)
        if after is not None:
            stmt = stmt.where(Account.address > after)
        # Fetch one extra row: its presence is what proves another page
        # exists, so next_cursor is only emitted when there IS a next page.
        rows = session.exec(stmt.order_by(Account.address).offset(offset).limit(limit + 1)).all()
        next_cursor = rows[limit - 1].address if len(rows) > limit else None
        accounts = rows[:limit]
        # Grand total for paging UIs (#2556): `total` stays the page count for
        # backward compatibility; `total_accounts` is the real table size.
        total_accounts = session.exec(select(func.count()).select_from(Account).where(Account.chain_id == chain_id)).one()
        return {
            "chain_id": chain_id,
            "accounts": [{"address": acc.address, "balance": acc.balance, "nonce": acc.nonce} for acc in accounts],
            "total": len(accounts),
            "total_accounts": total_accounts,
            "limit": limit,
            "offset": offset,
            "next_cursor": next_cursor,
        }


UNITS_PER_AIT = 36_000_000


@rate_limit(rate=60, per=60)
def get_supply(request: Request, chain_id: str | None = None) -> dict[str, Any]:
    """Circulating and total AIT supply aggregated over the committed `account` table.

    Fee burns net by omission — the apply path debits `value + fee` and credits
    only `value`, so `SUM(balance)` already excludes them. The one explicit
    exclusion is the bond-burn row that BOND_SLASH credits; its address is taken
    from the state-transition constant the writer uses, never a copy here.
    `account` is a committed table, so at a given `height` this figure is
    identical on every synced host. Read-only; no write path.
    """
    from ..state.state_transition import _BOND_BURN_ADDRESS

    chain_id = get_chain_id(chain_id)
    with session_scope(chain_id) as session:
        total_units = session.exec(
            select(func.coalesce(func.sum(Account.balance), 0)).where(Account.chain_id == chain_id)
        ).one()
        accounts_with_balance = session.exec(
            select(func.count()).select_from(Account).where(Account.chain_id == chain_id, Account.balance > 0)
        ).one()
        burn_row = session.get(Account, (chain_id, _BOND_BURN_ADDRESS))
        bond_burned = burn_row.balance if burn_row else 0
        head_height = session.exec(select(func.max(Block.height)).where(Block.chain_id == chain_id)).one()

    circulating = total_units - bond_burned
    return {
        "chain_id": chain_id,
        "height": head_height or 0,
        "total_balance_units": total_units,
        "bond_burned_units": bond_burned,
        "circulating_units": circulating,
        "circulating_ait": format((Decimal(circulating) / Decimal(UNITS_PER_AIT)).quantize(Decimal("0.00000001")), "f"),
        "accounts_with_balance": accounts_with_balance,
        "units_per_ait": UNITS_PER_AIT,
    }


def _touched_addresses_in_range(session: Any, chain_id: str, from_height: int, to_height: int) -> set[str]:
    """Sender/recipient addresses of txs sealed in (from_height, to_height]."""
    touched_addresses: set[str] = set()
    txs = session.exec(
        select(Transaction).where(
            Transaction.chain_id == chain_id,
            Transaction.block_height > from_height,  # type: ignore[operator]
            Transaction.block_height <= to_height,  # type: ignore[operator]
        )
    ).all()
    for tx in txs:
        if tx.sender:
            touched_addresses.add(tx.sender)
        if tx.recipient:
            touched_addresses.add(tx.recipient)
    return touched_addresses


def _chain_parameter_payloads(session: Any, chain_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Current + history chain-parameter rows for a delta payload.

    Consensus-relevant non-account state (chain_parameter holds
    governance_executors / bond_slash_authority) is outside the account
    state root, so it never appears in a diff — ship the current rows on
    every delta response or followers silently diverge.
    """
    chain_parameters = [
        {
            "parameter": p.parameter,
            "value": p.value,
            "proposal_id": p.proposal_id,
            "applied_height": p.applied_height,
        }
        for p in session.exec(select(ChainParameter).where(ChainParameter.chain_id == chain_id)).all()
    ]
    chain_parameter_history = [
        {
            "parameter": h.parameter,
            "value": h.value,
            "proposal_id": h.proposal_id,
            "applied_height": h.applied_height,
        }
        for h in session.exec(select(ChainParameterHistory).where(ChainParameterHistory.chain_id == chain_id)).all()
    ]
    return chain_parameters, chain_parameter_history


def _aux_payload_for_delta(session: Any, chain_id: str, from_block: Any) -> dict[str, Any]:
    """Side-effect table rows touched inside the synced range.

    Rows ship only when touched inside the synced range. The cutoff leans
    back by sync_aux_lookback_seconds because rows are written at
    RPC-submit time — before their tx seals — and to absorb clock skew.
    Missing from-block ⇒ ship everything (upserts are idempotent). Over the
    row cap ⇒ caller must fall back to a full snapshot rather than apply a
    partial table.
    """
    from datetime import timedelta

    aux_changed_since = None
    if from_block is not None and from_block[2] is not None:
        aux_changed_since = from_block[2] - timedelta(seconds=settings.sync_aux_lookback_seconds)
    return serialize_aux_rows(session, chain_id, changed_since=aux_changed_since, max_rows=settings.sync_aux_max_rows)


def get_state_delta(request: Request, from_height: int, to_height: int, chain_id: str | None = None) -> dict[str, Any]:
    """Return state delta (changed accounts) between two block heights.

    Used by followers for delta sync — only changed accounts are transferred
    instead of the full state snapshot. Falls back gracefully when historical
    state is not available.
    """
    import base64
    from aitbc.sync import compute_state_diff, encode_state_diff

    chain_id = get_chain_id(chain_id)

    # Validate gap
    max_blocks = getattr(settings, "sync_delta_max_blocks", 100)
    if to_height <= from_height:
        return {"error": "to_height must be greater than from_height"}
    if to_height - from_height > max_blocks:
        return {
            "error": f"Gap too large ({to_height - from_height} > {max_blocks})",
            "fallback": "full_sync",
        }

    with session_scope(chain_id) as session:
        # Get state roots at from_height and to_height
        from_block = session.exec(
            # Column-only: entity loads would hydrate selectin transactions/receipts.
            select(Block.height, Block.state_root, Block.timestamp).where(
                Block.chain_id == chain_id, Block.height == from_height
            )
        ).first()
        to_block = session.exec(
            select(Block.height, Block.state_root, Block.timestamp).where(
                Block.chain_id == chain_id, Block.height == to_height
            )
        ).first()

        if not to_block:
            return {"error": f"Block at height {to_height} not found"}

        from_state_root = (from_block[1] if from_block else "") or ""
        to_state_root = to_block[1] or ""

        touched_addresses = _touched_addresses_in_range(session, chain_id, from_height, to_height)
        chain_parameters, chain_parameter_history = _chain_parameter_payloads(session, chain_id)
        aux = _aux_payload_for_delta(session, chain_id, from_block)
        if aux["truncated"]:
            return {
                "error": "auxiliary state tables exceed sync_aux_max_rows — falling back",
                "fallback": "full_sync",
            }

        # If no touched addresses found (no transactions), there is no meaningful
        # state delta. A block that changed state without touching any transaction
        # sender/recipient cannot be expressed as a delta without historical state.
        # Return an empty diff when the roots match, otherwise fall back to full sync.
        if not touched_addresses:
            if from_state_root and from_state_root == to_state_root:
                return {
                    "diff": base64.b64encode(
                        encode_state_diff(
                            compute_state_diff({}, {}, from_height, to_height, from_state_root, to_state_root, chain_id)
                        )
                    ).decode("ascii"),
                    "from_height": from_height,
                    "to_height": to_height,
                    "from_state_root": from_state_root,
                    "to_state_root": to_state_root,
                    "account_count": 0,
                    "chain_parameters": chain_parameters,
                    "chain_parameter_history": chain_parameter_history,
                    "aux_state": aux["tables"],
                }
            return {
                "error": f"State changed between {from_height} and {to_height} without touched transactions",
                "fallback": "full_sync",
            }
        else:
            accounts = session.exec(
                select(Account).where(
                    Account.chain_id == chain_id,
                    Account.address.in_(touched_addresses),  # type: ignore[attr-defined]
                )
            ).all()

        # We don't have historical account state, so treat all touched accounts
        # as new (old_balance=0, old_nonce=0). The caller applies the new values.
        old_accounts: dict[str, tuple[int, int]] = {}
        new_accounts: dict[str, tuple[int, int]] = {acc.address: (acc.balance, acc.nonce) for acc in accounts}

        diff = compute_state_diff(
            old_accounts=old_accounts,
            new_accounts=new_accounts,
            from_height=from_height,
            to_height=to_height,
            from_state_root=from_state_root,
            to_state_root=to_state_root,
            chain_id=chain_id,
        )

        encoded = encode_state_diff(diff)
        encoded_b64 = base64.b64encode(encoded).decode("ascii")

        return {
            "diff": encoded_b64,
            "from_height": from_height,
            "to_height": to_height,
            "from_state_root": from_state_root,
            "to_state_root": to_state_root,
            "account_count": len(diff.changes),
            "chain_parameters": chain_parameters,
            "chain_parameter_history": chain_parameter_history,
            "aux_state": aux["tables"],
        }
