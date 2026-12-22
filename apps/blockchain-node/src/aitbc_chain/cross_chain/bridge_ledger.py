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
    response, _kind, _detail = _request_status(method, path, **kwargs)
    return response


def _request_status(method: str, path: str, **kwargs: Any) -> tuple[httpx.Response | None, str, str]:
    """Fire one request; classify the outcome for the outbox replay (#4881).

    Returns ``(response, kind, detail)``:

    - ``ok`` — 2xx response returned;
    - ``permanent`` — the ledger deliberately rejected the write with a 4xx
      that retrying can never fix (400 validation/monotonic-order, 401/403
      auth, 422). 404, 408 and 429 stay ``transient``: a 404 on a status
      writeback is propagation lag while the register is still parked, and
      408/429 are retryable by definition;
    - ``transient`` — transport failure, timeout, or 5xx — worth retrying.

    ``detail`` carries the HTTP status or exception text for dead-letter
    reasons and logs. The fire-and-log contract is unchanged: nothing here
    raises.
    """
    url = ledger_url()
    if not url:
        return None, "transient", "ledger url unset"
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, headers=_headers()) as client:
            response = client.request(method, f"{url}{path}", **kwargs)
        response.raise_for_status()
        return response, "ok", ""
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        detail = f"http {status}"
        kind = "permanent" if 400 <= status < 500 and status not in (404, 408, 429) else "transient"
        logger.warning("Bridge ledger %s %s failed: %s", method, path, e)
        return None, kind, detail
    # fire-and-log: a ledger outage never fails the caller
    except Exception as e:  # noqa: BLE001
        logger.warning("Bridge ledger %s %s failed: %s", method, path, e)
        return None, "transient", str(e)[:200]


def register_transfer(record: CrossChainTransfer) -> bool:
    """Idempotent upsert of a pending row into the shared ledger.

    Called by intake after the local row commit — write-through cache
    semantics: failure parks in ``bridge_ledger_outbox`` for retry (#4881),
    or dead-letters immediately when the ledger permanently rejects.
    """
    from .bridge_ledger_outbox import (
        _OP_REGISTER_TRANSFER,
        park_or_dead_letter,
        transfer_payload_from_record,
    )

    payload = transfer_payload_from_record(record)
    response, kind, detail = _request_status("POST", "/rpc/bridge/ledger/register", json=payload)
    if response is not None:
        return True
    park_or_dead_letter(
        _OP_REGISTER_TRANSFER,
        record.transfer_id,
        payload,
        error=f"register transfer failed: {detail}",
        kind=kind,
        detail=detail,
    )
    return False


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
    from .bridge_ledger_outbox import _OP_REGISTER_SWAP, park_or_dead_letter, swap_payload_from_record

    payload = swap_payload_from_record(record)
    response, kind, detail = _request_status("POST", "/rpc/bridge/ledger/swap/register", json=payload)
    if response is not None:
        return True
    park_or_dead_letter(
        _OP_REGISTER_SWAP,
        record.swap_id,
        payload,
        error=f"register swap failed: {detail}",
        kind=kind,
        detail=detail,
    )
    return False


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


def _request_raw(method: str, path: str, **kwargs: Any) -> httpx.Response | None:
    """Fire one request and return the raw response — no ``raise_for_status``.

    Unlike ``_request``/``_request_status`` the caller sees the HTTP status:
    the refund guard (#4949) must distinguish a definitive 404 (the ledger
    never saw the transfer) from a transport failure (release status
    unknowable). ``None`` means no response was produced at all.
    """
    url = ledger_url()
    if not url:
        return None
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, headers=_headers()) as client:
            return client.request(method, f"{url}{path}", **kwargs)
    # fire-and-log: a ledger outage never fails the caller
    except Exception as e:  # noqa: BLE001
        logger.warning("Bridge ledger %s %s failed: %s", method, path, e)
        return None


def fetch_transfer_verdict(transfer_id: str) -> tuple[str, dict[str, Any] | None]:
    """Tri-state shared-ledger read for the refund guard (#4949).

    ``fetch_transfer`` collapses "no such row" and "service unreachable"
    into ``None`` — the refund path must tell them apart: a definitive
    404 means the ledger never saw the transfer (fall through to the
    remaining evidence), while a transport/5xx/parse failure means the
    release status is unknowable and the caller fails closed.

    Returns ``("found", row)`` / ``("absent", None)`` /
    ``("unreachable", None)`` / ``("unconfigured", None)`` when
    ``BRIDGE_LEDGER_URL`` is unset — pre-ledger deployments keep the
    documented store-less gates.
    """
    if not ledger_url():
        return "unconfigured", None
    response = _request_raw("GET", f"/rpc/bridge/ledger/{quote(transfer_id, safe='')}")
    if response is None:
        return "unreachable", None
    if response.status_code == 404:
        return "absent", None
    if response.status_code != 200:
        logger.warning("Bridge ledger verdict read for %s returned http %s", transfer_id, response.status_code)
        return "unreachable", None
    try:
        data = response.json()
    except ValueError:
        logger.warning("Bridge ledger verdict response unreadable for %s", transfer_id)
        return "unreachable", None
    row = data.get("transfer") if isinstance(data, dict) else None
    if not isinstance(row, dict):
        return "unreachable", None
    return "found", row


def claim_transfer(
    transfer_id: str,
    kind: str,
    *,
    tx_hash: str | None = None,
    lease_seconds: int = 600,
) -> tuple[str, dict[str, Any] | None]:
    """Acquire the first-claim-wins mutex for one lane (#5006).

    Quad-state so the caller can fail closed precisely:

    - ``("claimed", row)`` — this lane now holds the mutex; emission may proceed.
    - ``("conflict", row)`` — the other lane holds it, or the transfer is
      terminal. The row says which; the caller must NOT emit.
    - ``("unreachable", None)`` — the ledger cannot answer. Emission must not
      proceed on a money path when the mutex is configured: both lanes are
      re-driven by their own machinery, so a false refusal self-heals while
      a false emission can double-pay.
    - ``("unconfigured", None)`` — no ``BRIDGE_LEDGER_URL``: pre-ledger
      deployment, the caller keeps legacy behaviour.
    """
    if not ledger_url():
        return "unconfigured", None
    payload = {"kind": kind, "tx_hash": tx_hash, "lease_seconds": lease_seconds}
    response = _request_raw("POST", f"/rpc/bridge/ledger/{quote(transfer_id, safe='')}/claim", json=payload)
    if response is None:
        return "unreachable", None
    if response.status_code == 409:
        try:
            detail = response.json().get("detail")
            row = detail.get("transfer") if isinstance(detail, dict) else None
        except ValueError:
            row = None
        return "conflict", row if isinstance(row, dict) else None
    if response.status_code != 200:
        logger.warning("Bridge ledger claim for %s returned http %s", transfer_id, response.status_code)
        return "unreachable", None
    try:
        data = response.json()
    except ValueError:
        logger.warning("Bridge ledger claim response unreadable for %s", transfer_id)
        return "unreachable", None
    row = data.get("transfer") if isinstance(data, dict) else None
    if not isinstance(row, dict):
        return "unreachable", None
    return "claimed", row


def write_status(
    transfer_id: str,
    status: str,
    *,
    target_tx_hash: str | None = None,
    proof_hash: str | None = None,
    confirm_time: datetime | None = None,
) -> bool:
    """Monotonic status writeback after relay/finalize — fire-and-log."""
    from .bridge_ledger_outbox import _OP_WRITE_STATUS, park_or_dead_letter

    payload = {
        "status": status,
        "target_tx_hash": target_tx_hash,
        "proof_hash": proof_hash,
        "confirm_time": confirm_time.isoformat() if confirm_time else None,
    }
    response, kind, detail = _request_status("POST", f"/rpc/bridge/ledger/{transfer_id}/status", json=payload)
    if response is not None:
        return True
    entity_id = f"{transfer_id}:{status}:{target_tx_hash or ''}"
    outbox_payload = {"transfer_id": transfer_id, **payload}
    park_or_dead_letter(
        _OP_WRITE_STATUS,
        entity_id,
        outbox_payload,
        error=f"status writeback failed: {detail}",
        kind=kind,
        detail=detail,
    )
    return False
