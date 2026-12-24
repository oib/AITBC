"""Exchange-settlement mirror vocabulary + path machinery.

Extracted from exchange_settlement_driver.py (the module crossed the 2000-line
ceiling) — pure data tables and pure path logic, no driver dependencies. The
driver re-exports every name so existing consumers (the monitor, the admin
vocab drift test) import unchanged.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


# The mirror's forward map — the wallet-side copy. A drift test pins it to
# the exchange handler's _TRADE_STATE_FORWARD; the ledger's own transitions
# are driven by the monitor, the map exists only for mirror replay.
_MIRROR_FORWARD: dict[str, frozenset[str]] = {
    # #3366 parity with the endpoint's _TRADE_STATE_FORWARD: 'failed' is
    # the operator write-off terminal, reachable only from the
    # pre-release states write-off may hit.
    "locked": frozenset({"releasing", "queued_reserve", "needs_review", "failed"}),
    "queued_reserve": frozenset({"releasing", "needs_review", "failed"}),
    # #3372: needs_review_release was dead vocabulary and stays removed.
    "releasing": frozenset({"released", "needs_review", "refund_pending"}),
    "released": frozenset({"settling", "queued_fee_settle", "needs_review_sweep", "refund_pending"}),
    "queued_fee_settle": frozenset({"settling", "needs_review_sweep"}),
    "settling": frozenset({"settled", "needs_review_sweep"}),
    "refund_pending": frozenset({"refunding", "queued_fee_refund", "needs_review_sweep"}),
    "queued_fee_refund": frozenset({"refunding", "needs_review_sweep"}),
    "refunding": frozenset({"refunded", "needs_review_sweep"}),
    "needs_review": frozenset({"releasing", "refund_pending"}),
    # #3048 parity with the endpoint's _TRADE_STATE_FORWARD: the sweep
    # state resumes along the sweep lanes only — terminal states are
    # reached through settling/refunding, never jumped to directly.
    "needs_review_sweep": frozenset({"settling", "refunding"}),
    "settled": frozenset(),
    "refunded": frozenset(),
    "failed": frozenset(),
}


# Canonical replay lanes — the happy-path states the ledger actually walks.
# Hop-count minimisation (BFS) is *wrong* here: it happily replays
# locked→needs_review→refund_pending→…, painting a review state the tape
# never saw. Each lane walks only its canonical states; queue/review states
# are "positions" that resume onto the spine.
_NEXT_SETTLE = {
    "locked": "releasing",
    "queued_reserve": "releasing",
    "needs_review": "releasing",
    "releasing": "released",
    "released": "settling",
    "queued_fee_settle": "settling",
    "needs_review_sweep": "settling",
    "settling": "settled",
}
_NEXT_REFUND = {
    "locked": "releasing",
    "queued_reserve": "releasing",
    "needs_review": "releasing",
    "releasing": "refund_pending",
    "released": "refund_pending",
    "refund_pending": "refunding",
    "queued_fee_refund": "refunding",
    "needs_review_sweep": "refunding",
    "refunding": "refunded",
}
# Off-spine targets: the canonical spine state that can step onto them.
_REVIEW_PARENTS = {
    "needs_review": ("locked", "releasing"),
    "queued_reserve": ("locked",),
    "queued_fee_settle": ("released",),
    "queued_fee_refund": ("refund_pending",),
    "needs_review_sweep": ("released", "settling", "refunding", "queued_fee_settle", "queued_fee_refund"),
}
_REFUND_TARGETS = frozenset({"refund_pending", "queued_fee_refund", "refunding", "refunded"})


def _mirror_path(current: str, target: str) -> list[str] | None:
    """The canonical lane path current→target, or None when the mirror is
    ahead of / off the ledger's lane (divergent — logged, never forced)."""
    if current == target:
        return []
    lane = _NEXT_REFUND if target in _REFUND_TARGETS else _NEXT_SETTLE

    def _walk(start: str, end: str) -> list[str] | None:
        path: list[str] = []
        state = start
        while state != end:
            nxt = lane.get(state)
            if nxt is None or nxt not in _MIRROR_FORWARD.get(state, frozenset()):
                return None
            path.append(nxt)
            state = nxt
            if len(path) > 8:
                return None
        return path

    if target in lane.values() or target in ("settled", "refunded"):
        return _walk(current, target)
    # Off-spine target (review/queue states): walk to a canonical parent,
    # then step on.
    for parent in _REVIEW_PARENTS.get(target, ()):
        sub = _mirror_path(current, parent)
        if sub is not None and target in _MIRROR_FORWARD.get(parent, frozenset()):
            return [*sub, target]
    # Direct-edge fallback (e.g. locked→needs_review).
    if target in _MIRROR_FORWARD.get(current, frozenset()):
        return [target]
    return None


def _mirror_hash_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Ledger hash columns -> mirror event fields (last writer wins for
    the AIT slot: settle leg, then refund leg)."""
    hashes: dict[str, Any] = {}
    if row.get("eth_tx_hash"):
        hashes["eth_tx_hash"] = row["eth_tx_hash"]
    if row.get("settle_ait_tx_hash"):
        hashes["ait_tx_hash"] = row["settle_ait_tx_hash"]
    if row.get("settle_fee_tx_hash"):
        hashes["fee_tx_hash"] = row["settle_fee_tx_hash"]
    if row.get("refund_tx_hash"):
        hashes["ait_tx_hash"] = row["refund_tx_hash"]
    return hashes


_LOCK_ANCHOR_COLUMN_SINCE = "2026-11-24"


def _legacy_anchorless(row: dict[str, Any]) -> bool:
    """True only for rows created before the lock_tx_hash column existed —
    the sole class allowed to skip the canonical/seal-depth lock checks.
    A missing/unparseable created_at fails CLOSED (non-legacy)."""
    created = str(row.get("created_at") or "")
    return bool(created) and created < _LOCK_ANCHOR_COLUMN_SINCE


def _settlement_identity_mismatch(
    existing: dict[str, Any],
    *,
    lock_tx_hash: str | None,
    seller_address: str,
    buyer_address: str,
    amount_ait: Decimal,
    eth_amount: Decimal,
) -> list[str]:
    """#5093: the identity fields where a pre-existing settlement row and the
    trade carrying its number disagree. Empty means same trade — the normal
    replay case, skipped silently. The lock hash is decisive only when both
    sides carry one (legacy rows predate the column); the weaker fields are
    compared regardless — in uncorrupted operation the row was built from
    this very trade, so any diff there is itself corruption evidence."""
    diffs: list[str] = []
    ex_lock = str(existing.get("lock_tx_hash") or "").lower()
    new_lock = (lock_tx_hash or "").lower()
    if ex_lock and new_lock and ex_lock != new_lock:
        diffs.append("lock_tx_hash")
    if str(existing.get("seller_address") or "").lower() != seller_address.lower():
        diffs.append("seller_address")
    if str(existing.get("buyer_address") or "").lower() != buyer_address.lower():
        diffs.append("buyer_address")
    if Decimal(str(existing.get("amount_ait") or "0")) != amount_ait:
        diffs.append("amount_ait")
    if Decimal(str(existing.get("eth_amount") or "0")) != eth_amount:
        diffs.append("eth_amount")
    return diffs
