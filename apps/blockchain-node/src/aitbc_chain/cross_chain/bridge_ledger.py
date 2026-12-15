"""Client for the rpc-hosted shared transfer ledger (issue #696, decision A).

The ledger lives as an HTTP surface inside the designated host's
``aitbc-blockchain-rpc`` process (``/rpc/bridge/ledger/*``) — no new unit,
no pg. Remote rpcs keep their local ``cross_chain_transfer`` row as a
write-through cache: intake still writes locally, then registers with the
service; the relayer reads its worklist from the service instead of the
local ``status='pending'`` scan.

Every function here is best-effort: an unreachable service logs a warning
and returns a falsy value — the caller skips the pass. Block sealing and
the local lock path are never on this dependency. When
``settings.bridge_ledger_url`` is unset the module is inert and the
caller keeps today's byte-for-byte local-scan behaviour.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from ..config import settings
from ..logger import get_logger

if TYPE_CHECKING:
    from ..models import CrossChainSwap, CrossChainTransfer

logger = get_logger(__name__)

_TIMEOUT_SECONDS = 5.0


def ledger_url() -> str:
    """Configured base URL of the ledger service, or "" when unarmed."""
    return str(getattr(settings, "bridge_ledger_url", "") or "").rstrip("/")


def ledger_enabled() -> bool:
    """True when BRIDGE_LEDGER_URL points at a ledger service."""
    return bool(ledger_url())


def _headers() -> dict[str, str]:
    # Dedicated key first: the ledger service may be a different host's rpc,
    # whose expected BLOCKCHAIN_RPC_API_KEY differs from the local one.
    key = os.environ.get("BRIDGE_LEDGER_API_KEY") or os.environ.get("BLOCKCHAIN_RPC_API_KEY")
    return {"X-API-Key": key} if key else {}


def _request(method: str, path: str, **kwargs: Any) -> httpx.Response | None:
    """Fire one request at the ledger service; None on any failure."""
    url = ledger_url()
    if not url:
        return None
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, headers=_headers()) as client:
            response = client.request(method, f"{url}{path}", **kwargs)
        response.raise_for_status()
        return response
    # fire-and-log: a ledger outage never fails the caller
    except Exception as e:  # noqa: BLE001
        logger.warning("Bridge ledger %s %s failed: %s", method, path, e)
        return None


def register_transfer(record: CrossChainTransfer) -> bool:
    """Idempotent upsert of a pending row into the shared ledger.

    Called by intake after the local row commit — write-through cache
    semantics: failure only logs, the local row stays the fallback copy.
    """
    payload = {
        "transfer_id": record.transfer_id,
        "source_chain": record.source_chain,
        "target_chain": record.target_chain,
        "sender": record.sender,
        "recipient": record.recipient,
        "amount": record.amount,
        "asset": record.asset,
        "status": record.status,
        "source_tx_hash": record.source_tx_hash,
        "lock_time": record.lock_time.isoformat() if record.lock_time else None,
        "release_amount": record.release_amount,
    }
    return _request("POST", "/rpc/bridge/ledger/register", json=payload) is not None


def fetch_pending(target_chain: str) -> list[dict[str, Any]] | None:
    """The relayer worklist for ``target_chain`` — None when the service failed.

    An empty list means "service reachable, nothing to relay"; ``None``
    means "service unreachable — skip the pass".
    """
    response = _request("GET", "/rpc/bridge/ledger/pending", params={"target_chain": target_chain})
    if response is None:
        return None
    try:
        data = response.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("Bridge ledger pending response unreadable: %s", e)
        return None
    rows = data.get("transfers") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        logger.warning("Bridge ledger pending response missing 'transfers' list")
        return None
    return [r for r in rows if isinstance(r, dict)]


def register_swap(record: CrossChainSwap) -> bool:
    """Idempotent upsert of a swap quote row into the shared ledger.

    Swap rows are node-local service state like transfers — without this
    write-through a ``swap_<id>`` resolves only on the intake node and 404s
    everywhere else (#4754). The ledger copy carries the quote fields; live
    status is always re-derived from the linked transfer row, so nothing
    here ever claims a terminal state the bridge did not reach.
    """
    payload = {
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
    return _request("POST", "/rpc/bridge/ledger/swap/register", json=payload) is not None


def fetch_swap(swap_id: str) -> dict[str, Any] | None:
    """Read one swap row from the shared ledger, if configured and reachable.

    Mirrors the local swap lookup: ``swap_id`` matches the primary key OR
    ``transfer_id``, so a caller holding only the transfer id still resolves
    the swap quote.
    """
    response = _request("GET", f"/rpc/bridge/ledger/swap/{quote(swap_id, safe='')}")
    if response is None:
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning("Bridge ledger swap response unreadable")
        return None
    row = data.get("swap") if isinstance(data, dict) else None
    return row if isinstance(row, dict) else None


def fetch_transfer(transfer_id: str) -> dict[str, Any] | None:
    """Read one transfer from the shared ledger, if configured and reachable."""
    response = _request("GET", f"/rpc/bridge/ledger/{quote(transfer_id, safe='')}")
    if response is None:
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning("Bridge ledger transfer response unreadable")
        return None
    row = data.get("transfer") if isinstance(data, dict) else None
    return row if isinstance(row, dict) else None


def write_status(
    transfer_id: str,
    status: str,
    *,
    target_tx_hash: str | None = None,
    proof_hash: str | None = None,
    confirm_time: datetime | None = None,
) -> bool:
    """Monotonic status writeback after relay/finalize — fire-and-log."""
    payload = {
        "status": status,
        "target_tx_hash": target_tx_hash,
        "proof_hash": proof_hash,
        "confirm_time": confirm_time.isoformat() if confirm_time else None,
    }
    return _request("POST", f"/rpc/bridge/ledger/{transfer_id}/status", json=payload) is not None
