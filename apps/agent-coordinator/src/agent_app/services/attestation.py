"""Buyer-attestation discovery and verification for task escrows (#3080/#3085).

The #3080 fix made an on-chain escrow release conditional on the buyer's
sealed ``software_job`` completion record — but only the provider executor
knew the ``job_tx_hash`` (it arrived as a ``task_attest`` message into a
volatile quote map). #3085 closes the structural unpaid-work deadlock: the
attestation is a *chain* fact, so this module discovers it coordinator-side
by job id and the release sweep settles escrows without any executor state.

The predicates below are the same binding ``POST /tasks/{id}/complete``
enforces (``_verify_buyer_attestation``) and the chain's
``_verify_job_tx_proof`` checks at release: a sealed ``GPU_MARKET`` tx
whose payload is ``action="software_job"``, ``status="completed"``, bound
to this escrow's ``job_id``/buyer/provider, sent by the buyer, carrying a
``result_hash`` and a parseable ``actual_cost``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import ait_to_units

from .chain_escrow import ChainEscrowClient

logger = get_logger(__name__)


class AttestationProbeError(RuntimeError):
    """The attestation chain probe failed — the answer is unknown, never "no attestation".

    ``find_sealed_attestation`` raises this (and only this means "could not
    tell") so money paths can defer a refund/release decision one sweep
    instead of acting on an unreadable chain answer.
    """


def attestation_payload(info: dict[str, Any]) -> dict[str, Any]:
    """Decode the transaction payload, tolerating a JSON string or junk."""
    payload = info.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    return payload if isinstance(payload, dict) else {}


def attestation_record_matches(info: dict[str, Any], payload: dict[str, Any], task_id: str, buyer: str, provider: str) -> bool:
    """True when the tx is the buyer-signed software_job record for this escrow."""
    from aitbc.crypto.signature_recovery import canonical_address

    return (
        info.get("type") == "GPU_MARKET"
        and payload.get("action") == "software_job"
        and payload.get("status") == "completed"
        and payload.get("job_id") == task_id
        and bool(payload.get("result_hash"))
        and canonical_address(str(payload.get("buyer_address") or "")) == buyer
        and canonical_address(str(payload.get("provider_address") or "")) == provider
        and canonical_address(str(info.get("sender") or "")) == buyer
    )


def attestation_sealed(info: dict[str, Any]) -> bool:
    """True only when the attestation tx is confirmed in a sealed block."""
    return info.get("status") == "confirmed" and info.get("block_height") is not None and info.get("state") != "pending"


def chain_position(info: dict[str, Any] | None) -> tuple[int, int] | None:
    """Seal-order position ``(block_height, transaction_id)`` of a chain record (#3382).

    ``None`` when the record cannot be ordered — a pending mempool view, a
    probe that answered without ids, or junk. Callers treat ``None`` as
    unknown, never as "before" or "after".
    """
    if not isinstance(info, dict):
        return None
    height = info.get("block_height")
    tx_id = info.get("transaction_id")
    if height is None or tx_id is None:
        return None
    try:
        return (int(height), int(tx_id))
    except (TypeError, ValueError):
        return None


def attested_result_matches(payload: dict[str, Any], claimed_result_hash: Any) -> bool:
    """An asserted result_hash must equal the buyer-attested one (or be absent)."""
    return claimed_result_hash is None or str(claimed_result_hash).lower() == str(payload.get("result_hash")).lower()


def attested_cost_units(payload: dict[str, Any]) -> int | None:
    """The buyer-attested ``actual_cost`` in compute-units, or ``None``.

    ``None`` when the record carries no parseable cost — a release billed
    against it could not be bounded, so callers must treat it as unusable.
    """
    try:
        return ait_to_units(str(payload.get("actual_cost")))
    except (ArithmeticError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class SealedAttestation:
    """A verified buyer attestation discovered on-chain (#3085)."""

    tx_hash: str
    payload: dict[str, Any]
    attested_units: int


def _row_sort_key(row: dict[str, Any]) -> tuple[int, int]:
    """Newest-first ordering for attestation candidates."""
    tx_id = row.get("transaction_id")
    try:
        tx_id_i = int(tx_id) if tx_id is not None else 0
    except (TypeError, ValueError):
        tx_id_i = 0
    height = row.get("block_height")
    try:
        height_i = int(height) if height is not None else 0
    except (TypeError, ValueError):
        height_i = 0
    return (tx_id_i, height_i)


_ATTESTATION_PAGE_SIZE = 50
# Hard bound on scan depth: past this the probe is *unknown*, never "absent".
# Seal order equals ``transaction_id`` order, so rows older than the escrow
# lock's ``not_before`` position can never match — the scan stops there
# instead of paging through the job's whole history.
_ATTESTATION_MAX_PAGES = 20


def _attestation_row_key(row: dict[str, Any]) -> int | None:
    """The ``transaction_id`` cursor for a row, or ``None`` when unusable."""
    raw = row.get("transaction_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _scan_attestation_rows(
    rows: list[dict[str, Any]],
    *,
    task_id: str,
    buyer_c: str,
    provider_c: str,
    not_before: tuple[int, int] | None,
    best: SealedAttestation | None,
    best_key: tuple[int, int] | None,
) -> tuple[SealedAttestation | None, tuple[int, int] | None]:
    """Apply the binding predicate to one page; keep the newest match."""
    for row in rows:
        if not attestation_sealed(row):
            continue
        payload = attestation_payload(row)
        # Re-check the party binding with canonicalised addresses — the
        # /transactions row's ``sender``/payload fields are the same shape
        # transaction_status returns, but the list path never went through
        # _verify_buyer_attestation, so run the full predicate here.
        info_for_match = dict(row)
        if not attestation_record_matches(info_for_match, payload, task_id, buyer_c, provider_c):
            continue
        units = attested_cost_units(payload)
        if units is None or units <= 0:
            continue
        if not_before is not None:
            pos = chain_position(row)
            if pos is None or pos <= not_before:
                continue
        tx_hash = row.get("tx_hash")
        if not isinstance(tx_hash, str) or not tx_hash:
            continue
        key = _row_sort_key(row)
        if best is None or (best_key is not None and key > best_key):
            best = SealedAttestation(tx_hash=tx_hash, payload=payload, attested_units=units)
            best_key = key
    return best, best_key


def _page_boundary_reached(page: list[dict[str, Any]], not_before: tuple[int, int]) -> bool:
    """True when the page's oldest row is already at/before ``not_before``.

    ``transaction_id`` order is seal order and ``chain_position`` is
    ``(block_height, transaction_id)`` — both monotone in seal order — so
    once the oldest row on a page sits at or before the lock position,
    every row on older pages is older still and cannot satisfy the
    ``pos > not_before`` requirement. Unorderable rows make the answer
    unknown, never "reached".
    """
    oldest_id: int | None = None
    oldest_pos: tuple[int, int] | None = None
    for row in page:
        tx_id = _attestation_row_key(row)
        if tx_id is None:
            return False
        pos = chain_position(row)
        if pos is None:
            return False
        if oldest_id is None or tx_id < oldest_id:
            oldest_id = tx_id
            oldest_pos = pos
    return oldest_pos is not None and oldest_pos <= not_before


def find_sealed_attestation(
    client: ChainEscrowClient,
    *,
    task_id: str,
    chain_id: str | None,
    buyer: str,
    provider: str,
    not_before: tuple[int, int] | None = None,
) -> SealedAttestation | None:
    """Discover the buyer's sealed ``software_job`` attestation for ``task_id``.

    Queries the chain's transaction index for ``GPU_MARKET`` records bound
    to the job id and applies the same binding the ``/complete`` path
    enforces. When several valid records exist (a buyer re-attesting), the
    newest sealed one wins — it is the buyer's latest word on the result.

    ``not_before`` is the seal position of *this* escrow instance's lock
    (#3382): an attestation that sealed at or before the lock cannot belong
    to the work this lock funded — a previous escrow instance's record
    under the same task_id must never release this row. Rows that cannot be
    ordered are skipped when ``not_before`` is set.

    Returns ``None`` only when the probe succeeded and no usable attestation
    exists — a proven absence a refund decision may act on. A failed probe
    raises :class:`AttestationProbeError` so callers can tell "unknown"
    from "absent"; the release path re-verifies the chosen hash through
    ``transaction_status`` semantics anyway via the chain's own
    ``_verify_job_tx_proof`` at settle time.
    """
    from aitbc.crypto.signature_recovery import canonical_address

    buyer_c = canonical_address(buyer)
    provider_c = canonical_address(provider)
    # #3392: a short page is *not* proof of absence — sender-chosen junk
    # rows can push the real attestation out of the newest-50 window.
    # Page with ``before_id`` until a short page proves the index is
    # exhausted (or the lock-position boundary proves nothing older can
    # match); hitting the page cap is unknown, never absent.
    best: SealedAttestation | None = None
    best_key: tuple[int, int] | None = None
    before_id: int | None = None
    for _page in range(_ATTESTATION_MAX_PAGES):
        page = client.list_transactions(
            transaction_type="GPU_MARKET",
            job_id=task_id,
            chain_id=chain_id,
            limit=_ATTESTATION_PAGE_SIZE,
            before_id=before_id,
        )
        if page is None:
            logger.debug("Attestation probe for task %s failed — unknown, not absent", task_id)
            raise AttestationProbeError(f"attestation probe failed for task {task_id}")
        best, best_key = _scan_attestation_rows(
            page,
            task_id=task_id,
            buyer_c=buyer_c,
            provider_c=provider_c,
            not_before=not_before,
            best=best,
            best_key=best_key,
        )
        # Pages descend in transaction_id and the winner key is
        # tx_id-primary: once a match exists, older pages can only hold
        # strictly older candidates that can never displace it.
        if best is not None:
            break
        if len(page) < _ATTESTATION_PAGE_SIZE:
            break
        row_ids = [_attestation_row_key(row) for row in page]
        if any(tx_id is None for tx_id in row_ids):
            logger.debug("Attestation probe for task %s hit unpageable rows — unknown", task_id)
            raise AttestationProbeError(f"attestation probe could not page for task {task_id}")
        before_id = min(tx_id for tx_id in row_ids if tx_id is not None)
        if not_before is not None and _page_boundary_reached(page, not_before):
            break
    else:
        logger.debug("Attestation probe for task %s exceeded %d pages — unknown", task_id, _ATTESTATION_MAX_PAGES)
        raise AttestationProbeError(f"attestation probe exceeded page cap for task {task_id}")
    return best
