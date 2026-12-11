"""Bid/escrow chain-truth probes for the fixed-price offer lifecycle (#4553).

The market database cannot be atomic with the chain escrow create. Expiry
and recovery therefore key off chain truth — sealed settlement legs, a
sealed lock, or a lock still live in the mempool — and treat an inconclusive
probe as unknown rather than absent.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils.tx_status import tx_sealed_for_money
from aitbc.utils.units import ait_to_units

_PROBE_ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RuntimeError)

BID_ESCROW_AWAITING_LOCK = "awaiting_buyer_lock"
BID_ESCROW_CREATE_IN_PROGRESS = "create_in_progress"
BID_ESCROW_CREATED = "created"
BID_ESCROW_LOCK_FAILED = "lock_failed"
BID_ESCROW_RELEASED = "released"
BID_ESCROW_REFUNDED = "refunded"
BID_ESCROW_UNFUNDED_EXPIRED = "unfunded_expired"

# Expired rows in these probe-proven terminal states no longer need late-release
# scans: a proven-unfunded expiry cannot legitimately re-arm, and a refunded
# escrow cannot later release on the same lock. `released` is deliberately not
# terminal here — a released row with no adopted tx_hash still needs recovery.
BID_ESCROW_EXPIRY_TERMINAL_STATES = frozenset({BID_ESCROW_REFUNDED, BID_ESCROW_UNFUNDED_EXPIRED})

ESCROW_CHAIN_FUNDED = "funded"
ESCROW_CHAIN_UNFUNDED = "unfunded"
ESCROW_CHAIN_RELEASED = "released"
ESCROW_CHAIN_REFUNDED = "refunded"
ESCROW_CHAIN_UNKNOWN = "unknown"

_LOCK_MATERIAL_KEYS = frozenset({"lock_tx", "lock_signature", "lock_nonce", "lock_fee"})


def booking_carries_lock_material(booking_data: dict[str, Any]) -> bool:
    """True when the booking body carries any buyer-lock field."""
    return any(booking_data.get(key) is not None for key in _LOCK_MATERIAL_KEYS)


def initial_bid_escrow_status(booking_data: dict[str, Any]) -> str:
    """Escrow state stamped atomically with the bid row.

    ``create_in_progress`` is deliberately not a success claim: it means the
    booking carried complete-looking material and the post-commit chain call
    still owes the outcome. A crash before that call therefore remains
    visibly escrow-intended instead of reverting to a direct-payment rail.
    """
    if booking_carries_lock_material(booking_data):
        return BID_ESCROW_CREATE_IN_PROGRESS
    return BID_ESCROW_AWAITING_LOCK


def _payload_dict(tx: dict[str, Any]) -> dict[str, Any]:
    payload = tx.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def escrow_release_billed_units(tx: dict[str, Any]) -> int | None:
    """The positive gross compute-units a settlement-signed release says it bills.

    ``value`` on an ESCROW_RELEASE is the provider's net leg after the chain
    escrow fee; it must not be compared directly with the fixed booking
    price. The settlement authority signs the gross billing into
    ``payload.billed`` precisely so off-chain observers can prove what the
    leg settles without mirroring the chain's fee rule. Missing or malformed
    gross evidence is unproven, never zero-priced proof.
    """
    if tx.get("type") != "ESCROW_RELEASE":
        return None
    billed = _payload_dict(tx).get("billed")
    if isinstance(billed, bool) or not isinstance(billed, int) or billed <= 0:
        return None
    return billed


def escrow_lock_matches_booking(tx: dict[str, Any], bid: Any, provider: str | None) -> bool:
    """True when an ESCROW_LOCK carries exactly this booking's economic terms.

    A wrong-provider or wrong-amount lock still means buyer money may be
    locked, so callers treat it as unknown rather than absent; it simply
    cannot count as the valid funding lock for this booking.
    """
    if tx.get("type") != "ESCROW_LOCK" or not provider:
        return False
    try:
        expected_sender = canonical_address(str(bid.buyer or ""))
        tx_sender = canonical_address(str(tx.get("sender") or tx.get("from") or ""))
        expected_provider = canonical_address(str(provider))
        payload_provider = canonical_address(str(_payload_dict(tx).get("provider") or ""))
        expected_amount = ait_to_units(bid.price)
        tx_amount = int(tx.get("value", tx.get("amount", 0)) or 0)
    except (TypeError, ValueError):
        return False
    return (
        tx_sender == expected_sender
        and payload_provider == expected_provider
        and expected_amount > 0
        and tx_amount == expected_amount
    )


async def sealed_escrow_txs_for_job(
    rpc_client: Any, tx_type: str, job_id: str, *, chain_id: str | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    """Return all confirmed/sealed settlement txs of ``tx_type`` for one job.

    The strict query refuses a full window: with a truncated result set,
    neither absence nor aggregate settlement value is proven.
    """
    txs = await rpc_client.query_transactions(tx_type, job_id=job_id, limit=limit, chain_id=chain_id, strict=True)
    return [
        tx
        for tx in txs
        if isinstance(tx, dict)
        and tx.get("type") == tx_type
        and _payload_dict(tx).get("job_id") == job_id
        and tx_sealed_for_money(tx)
    ]


async def sealed_escrow_tx_for_job(
    rpc_client: Any, tx_type: str, job_id: str, *, chain_id: str | None = None
) -> dict[str, Any] | None:
    """Return the first confirmed/sealed settlement tx of ``tx_type`` for one job."""
    txs = await sealed_escrow_txs_for_job(rpc_client, tx_type, job_id, chain_id=chain_id)
    return txs[0] if txs else None


async def bid_escrow_chain_state(
    rpc_client: Any, bid: Any, *, chain_id: str | None = None, provider: str | None = None
) -> str:
    """Return funded/refunded/released/unfunded/unknown chain truth for a bid.

    ``released`` and ``funded`` both hold the market reservation: money is
    either already paid through escrow or locked/in flight and must never be
    bypassed by expiry or direct payment. ``refunded`` and ``unfunded`` do
    not hold it. Any transport, malformed-window, or shape failure is
    ``unknown`` — never proof that no lock exists.
    """
    try:
        if await sealed_escrow_tx_for_job(rpc_client, "ESCROW_RELEASE", bid.id, chain_id=chain_id):
            return ESCROW_CHAIN_RELEASED
        if await sealed_escrow_tx_for_job(rpc_client, "ESCROW_REFUND", bid.id, chain_id=chain_id):
            return ESCROW_CHAIN_REFUNDED
        sealed_locks = await sealed_escrow_txs_for_job(rpc_client, "ESCROW_LOCK", bid.id, chain_id=chain_id)
        if any(escrow_lock_matches_booking(tx, bid, provider) for tx in sealed_locks):
            return ESCROW_CHAIN_FUNDED
        if sealed_locks:
            # A lock exists for this job/bid lifecycle but does not carry the
            # booking terms. Funds may be locked even though they cannot fund
            # this escrow; that is an operator-recovery state, not absence.
            return ESCROW_CHAIN_UNKNOWN
        pending_locks = await rpc_client.find_pending_escrow_locks(bid.id, bid.buyer, chain_id=chain_id)
        if any(escrow_lock_matches_booking(tx, bid, provider) for tx in pending_locks):
            return ESCROW_CHAIN_FUNDED
        if pending_locks:
            return ESCROW_CHAIN_UNKNOWN
        return ESCROW_CHAIN_UNFUNDED
    except _PROBE_ERRORS:
        return ESCROW_CHAIN_UNKNOWN
