"""Shared state root computation utilities.

Used by both consensus/poa.py (block proposal) and sync.py (block verification).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from ..logger import get_logger
from ..models import Account
from .merkle_patricia_trie import StateManager

logger = get_logger(__name__)


def compute_state_root_full(session: Session, chain_id: str, deadline: float | None = None) -> str | None:
    """Compute state root from current account state (full recompute).

    Loads ALL accounts from the DB and builds a new trie.
    Use as fallback when no account_map is available.

    Uses a raw SQL query instead of the ORM select so that any account rows
    updated with ``session.execute(text(...))`` inside the same transaction are
    reflected in the trie, even when Account instances in the session's
    identity map still hold stale in-memory balance/nonce values.

    ``deadline`` (#2003) is an optional absolute ``time.monotonic()`` budget
    threaded into the pure-Python row-build and trie loops; an expired budget
    raises ``TimeoutError`` (re-raised, not swallowed) so callers such as the
    attestation post-state probe can map it to their timeout refusal.
    """
    try:
        state_manager = StateManager()
        rows = [
            (row[0], row[1], row[2])
            for row in session.execute(
                text("SELECT address, balance, nonce FROM account WHERE chain_id = :chain_id"),
                {"chain_id": chain_id},
            ).all()
        ]
        # Feed the raw rows straight into the trie builder (#3871): the
        # previous path wrapped every row in an Account ORM object plus a
        # keyed dict — ~2-4KiB of transient per account on top of the row
        # itself. ``compute_state_root_rows`` produces the identical root
        # (the MPT root depends on the key/value set, not insertion order,
        # and ``_encode_address`` canonicalizes each key the same way).
        root = state_manager.compute_state_root_rows(rows, deadline=deadline)
        return "0x" + root.hex()
    except TimeoutError:
        raise
    except (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
        logger.warning("Failed to compute state root (full): %s", e)
        return None


def compute_state_root_full_rows(session: Session, chain_id: str, deadline: float | None = None) -> str | None:
    """Compute state root from current account state (full recompute, row path).

    Same query and same resulting root as :func:`compute_state_root_full`,
    but feeds ``(address, balance, nonce)`` tuples straight into
    ``StateManager.compute_state_root_rows`` — no per-account ``Account``
    objects are constructed, which roughly halves the transient footprint
    on large states (#3873). Used by the sync apply paths that already hold
    a session transaction open.

    ``deadline`` has the same meaning as in :func:`compute_state_root_full`.
    """
    try:
        state_manager = StateManager()
        rows: list[tuple[Any, Any, Any]] = [
            (row[0], row[1], row[2])
            for row in session.execute(
                text("SELECT address, balance, nonce FROM account WHERE chain_id = :chain_id"),
                {"chain_id": chain_id},
            )
        ]
        root = state_manager.compute_state_root_rows(rows, deadline=deadline)
        return "0x" + root.hex()
    except TimeoutError:
        raise
    except (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
        logger.warning("Failed to compute state root (full rows): %s", e)
        return None


def compute_state_root_incremental(
    session: Session,
    chain_id: str,
    account_map: dict[str, Account],
    changed_addresses: set[str],
) -> str | None:
    """Compute state root incrementally.

    Builds the trie from the batch-fetched account_map, then updates only
    the changed accounts. This avoids loading ALL accounts from the DB.

    Args:
        session: Database session (for reading updated account balances).
        chain_id: Chain identifier.
        account_map: In-memory account state (pre-fetched from DB).
        changed_addresses: Set of addresses that were modified during tx processing.

    Returns:
        State root hex string (e.g., "0x..."), or None on error.
    """
    try:
        state_manager = StateManager()
        # Build initial trie from account_map (already batch-fetched)
        for address, account in sorted(account_map.items()):
            state_manager.update_account(address, account.balance, account.nonce)
        # Incrementally update only accounts that changed during the tx loop
        for address in changed_addresses:
            acc = session.get(Account, (chain_id, address))
            if acc is not None:
                state_manager.update_account(address, acc.balance, acc.nonce)
            else:
                # Account may have been deleted — set to 0
                state_manager.update_account(address, 0, 0)
        root = state_manager.get_root()
        return "0x" + root.hex()
    except (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
        logger.warning("Failed to compute state root (incremental): %s", e)
        return None
