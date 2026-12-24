"""AIT->ETH withdrawal rows and release-attempt audit for the shared bridge
ledger.

Split out of ``bridge_db.py`` (pure code motion): ``eth_withdrawals``
lifecycle plus the ETH-14 ``eth_withdrawal_release_attempts`` audit table.
Connection handling, ``DB_PATH`` and the schema live in ``bridge_db`` —
helpers are imported back from that module so a monkeypatched
``bridge_db.DB_PATH`` keeps applying here.
"""

import sqlite3
from collections.abc import Collection
from decimal import Decimal
from typing import Any

from wallet_app.utc_time import utc_now_iso

from .bridge_db import _canon_tx_hash, _connect_db


def insert_withdrawal(
    ait_tx_hash: str,
    from_address: str,
    eth_address: str,
    amount_ait: Decimal,
    fee_ait: Decimal,
    net_ait: Decimal,
    amount_eth: Decimal,
    status: str = "pending",
    error: str | None = None,
    ait_block_height: int | None = None,
    ait_block_hash: str | None = None,
) -> str:
    """Record a new ETH withdrawal request."""
    import uuid

    # #3341: ait_tx_hash is the dedupe key — store the canonical spelling
    # (same contract as eth_deposits.tx_hash, #668) so a change in the
    # node's hash spelling can never make history look new.
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)
    # #3342: full uuid — the old 8-hex-char id was a 32-bit space whose
    # collisions surfaced as a misleading ait_tx_hash error.
    withdrawal_id = f"withdrawal_{uuid.uuid4().hex}"

    conn = _connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO eth_withdrawals (
                id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                amount_eth, status, error, created_at, ait_block_height, ait_block_hash
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                withdrawal_id,
                ait_tx_hash,
                from_address,
                eth_address,
                amount_ait,
                fee_ait,
                net_ait,
                amount_eth,
                status,
                error,
                utc_now_iso(),
                ait_block_height,
                ait_block_hash,
            ),
        )
        conn.commit()
        return withdrawal_id
    except sqlite3.IntegrityError as e:
        # #3342: the PK is `id` and ait_tx_hash is UNIQUE — name the
        # column that actually collided instead of always blaming the hash.
        if "eth_withdrawals.id" in str(e):
            raise ValueError(f"Withdrawal id collision for {withdrawal_id}") from None
        raise ValueError(f"Withdrawal with ait_tx_hash {ait_tx_hash} already exists") from None
    finally:
        conn.close()


def get_withdrawal_by_ait_tx_hash(ait_tx_hash: str) -> dict[str, Any] | None:
    """Get a withdrawal by its AIT transaction hash."""
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341: match the stored spelling
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                amount_eth, status, eth_tx_hash, refund_tx_hash, error, created_at,
                released_at, completed_at, refunded_at, release_nonce, retry_count,
                ait_block_height, ait_block_hash, refund_envelope
            FROM eth_withdrawals
            WHERE ait_tx_hash = ?
            """,
            (ait_tx_hash,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "fee_ait",
        "net_ait",
        "amount_eth",
        "status",
        "eth_tx_hash",
        "refund_tx_hash",
        "error",
        "created_at",
        "released_at",
        "completed_at",
        "refunded_at",
        "release_nonce",
        "retry_count",
        "ait_block_height",
        "ait_block_hash",
        "refund_envelope",
    ]
    return dict(zip(keys, row, strict=False))


def get_pending_withdrawals() -> list[dict[str, Any]]:
    """Withdrawals whose ETH leg is live or still owed — the reserve set.

    #3338: 'awaiting_depth' rows belong here — they are priced withdrawals
    #waiting on seal depth and will release ETH shortly, so the shared
    #float reserve must see them (they carry a best-effort amount_eth
    #estimate until the drain re-prices at promotion). 'failed' rows are
    #excluded: their ETH release was proven unsent and the only pending
    #obligation is the AIT refund, which draws on the AIT side, not the
    #ETH float. 'rejected'/'orphaned'/'refunded'/'completed' never send.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                amount_eth, status, eth_tx_hash, refund_tx_hash, error, created_at,
                released_at, completed_at, refunded_at, release_nonce,
                ait_block_height, ait_block_hash
            FROM eth_withdrawals
            WHERE status IN ('pending', 'insufficient_reserve', 'awaiting_depth', 'releasing',
                             'needs_review', 'releasing_retry', 'needs_review_release')
            ORDER BY created_at ASC
            """,
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "fee_ait",
        "net_ait",
        "amount_eth",
        "status",
        "eth_tx_hash",
        "refund_tx_hash",
        "error",
        "created_at",
        "released_at",
        "completed_at",
        "refunded_at",
        "release_nonce",
        "ait_block_height",
        "ait_block_hash",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


def get_resumable_withdrawals() -> list[dict[str, Any]]:
    """Withdrawals left mid-release ('releasing'/'releasing_retry') or
    unverifiable ('needs_review').

    A crash between the ETH broadcast and the status write leaves a
    'releasing' row; the monitor re-verifies these against the chain
    on every poll and after restart instead of retrying or refunding
    blindly. 'releasing_retry' rows are operator-driven re-releases —
    they are re-verified the same way, but a proven failure parks them
    at 'needs_review_release' instead of auto-refunding. That parked
    status is deliberately NOT resumable: only an operator moves it.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                amount_eth, status, eth_tx_hash, refund_tx_hash, error, created_at,
                released_at, completed_at, refunded_at, release_nonce,
                ait_block_height, ait_block_hash
            FROM eth_withdrawals
            WHERE status IN ('releasing', 'needs_review', 'releasing_retry')
            ORDER BY created_at ASC
            """,
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "fee_ait",
        "net_ait",
        "amount_eth",
        "status",
        "eth_tx_hash",
        "refund_tx_hash",
        "error",
        "created_at",
        "released_at",
        "completed_at",
        "refunded_at",
        "release_nonce",
        "ait_block_height",
        "ait_block_hash",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


def get_awaiting_depth_withdrawals() -> list[dict[str, Any]]:
    """Withdrawals recorded before they reached BRIDGE_WITHDRAW_SEAL_DEPTH.

    The monitor re-checks these every poll: once the chain head clears
    their recorded ait_block_height by the required depth — and a
    canonical lookup still shows the tx sealed in that same block — they
    move to 'pending' and enter the normal release path. A tx that
    vanished from the canonical chain became 'orphaned' — the reorg
    already un-burned the AIT, so no refund is needed.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, ait_block_height,
                ait_block_hash, status, created_at
            FROM eth_withdrawals
            WHERE status = 'awaiting_depth'
            ORDER BY created_at ASC
            """,
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "ait_block_height",
        "ait_block_hash",
        "status",
        "created_at",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


def get_pending_release_withdrawals() -> list[dict[str, Any]]:
    """Priced 'pending'/'insufficient_reserve' withdrawals whose ETH
    release never ran (or was parked by a #3331 cap/reserve gate).

    #3072: a ReserveUnknownError (or a crash between the priced insert and
    the release) leaves the row 'pending' — ledgered and reserve-counted,
    but nothing re-drove it, so it would sit forever. The monitor's
    pending-release drain retries these every poll; 'failed'/'releasing'/
    'needs_review' rows are owned by other passes and are excluded.
    #3328: 'insufficient_reserve' rows (low float at release time) join
    the same drain — the float recovers, the release re-drives.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, amount_eth,
                status, created_at, refund_tx_hash
            FROM eth_withdrawals
            WHERE status IN ('pending', 'insufficient_reserve')
            ORDER BY created_at ASC
            """,
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "amount_eth",
        "status",
        "created_at",
        "refund_tx_hash",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


def update_withdrawal_block(ait_tx_hash: str, ait_block_height: int, ait_block_hash: str | None) -> bool:
    """Refresh the sealing block on an awaiting-depth row after a reorg."""
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE eth_withdrawals SET ait_block_height = ?, ait_block_hash = ? WHERE ait_tx_hash = ?",
            (ait_block_height, ait_block_hash, ait_tx_hash),
        )
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def update_withdrawal_pricing(ait_tx_hash: str, *, fee_ait: Decimal, net_ait: Decimal, amount_eth: Decimal) -> bool:
    """Fill in the priced legs on a row inserted before pricing existed.

    'awaiting_depth' rows carry a best-effort amount_eth estimate (#3338)
    so the reserve sees them while they wait for depth; when the drain
    promotes one to 'pending' it re-prices and stores the payout price so
    the ledger (and the payout audit) shows what is actually paid.
    """
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE eth_withdrawals SET fee_ait = ?, net_ait = ?, amount_eth = ? WHERE ait_tx_hash = ?",
            (fee_ait, net_ait, amount_eth, ait_tx_hash),
        )
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def get_all_withdrawals(limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get all withdrawals with pagination."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                amount_eth, status, eth_tx_hash, refund_tx_hash, error, created_at,
                released_at, completed_at, refunded_at, release_nonce,
                ait_block_height, ait_block_hash
            FROM eth_withdrawals
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "fee_ait",
        "net_ait",
        "amount_eth",
        "status",
        "eth_tx_hash",
        "refund_tx_hash",
        "error",
        "created_at",
        "released_at",
        "completed_at",
        "refunded_at",
        "release_nonce",
        "ait_block_height",
        "ait_block_hash",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


# Withdrawal lifecycle statuses — the ?status= whitelist for
# GET /v1/bridge/withdrawals (#3319). Mirrors the vocabulary written by
# insert_withdrawal/update_withdrawal_status, the withdraw monitor, and the
# admin CLI ('orphaned' is the #3326 terminal verdict for a reorg-un-burned
# AIT leg).
_WITHDRAWAL_STATUSES = frozenset(
    {
        "pending",
        "awaiting_depth",
        "insufficient_reserve",
        "releasing",
        "releasing_retry",
        "released",
        "needs_review",
        "needs_review_release",
        "completed",
        "refunded",
        "failed",
        "orphaned",
        # #5030: 'rejected' is written by the withdraw monitor on a chain
        # refusal but was missing here — the rows an operator must find for
        # the #5012 rejection path could not be listed (422 on the filter).
        "rejected",
    }
)

_WITHDRAWAL_SELECT_COLS = """
    id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
    amount_eth, status, eth_tx_hash, refund_tx_hash, error, created_at,
    released_at, completed_at, refunded_at, release_nonce,
    ait_block_height, ait_block_hash
"""

_WITHDRAWAL_KEYS = [
    "id",
    "ait_tx_hash",
    "from_address",
    "eth_address",
    "amount_ait",
    "fee_ait",
    "net_ait",
    "amount_eth",
    "status",
    "eth_tx_hash",
    "refund_tx_hash",
    "error",
    "created_at",
    "released_at",
    "completed_at",
    "refunded_at",
    "release_nonce",
    "ait_block_height",
    "ait_block_hash",
]


def get_withdrawals_by_status(status: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get withdrawals filtered to one lifecycle status, newest first (#3319).

    ``status`` is bound as a parameter; callers validate it against
    ``_WITHDRAWAL_STATUSES`` before reaching the route layer.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT {_WITHDRAWAL_SELECT_COLS}
        FROM eth_withdrawals
        WHERE status = ?
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
        """,  # nosec
        (status, limit, offset),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_WITHDRAWAL_KEYS, row, strict=False)) for row in rows]


def count_withdrawals(status: str | None = None) -> int:
    """COUNT(*) over eth_withdrawals, optionally narrowed to one status (#3319)."""
    conn = _connect_db()
    cursor = conn.cursor()
    if status is None:
        cursor.execute("SELECT COUNT(*) FROM eth_withdrawals")
    else:
        cursor.execute("SELECT COUNT(*) FROM eth_withdrawals WHERE status = ?", (status,))
    total = cursor.fetchone()[0]
    conn.close()
    return int(total)


def update_withdrawal_status(
    ait_tx_hash: str,
    status: str,
    eth_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    error: str | None = None,
    release_nonce: int | None = None,
    expected_statuses: Collection[str] | None = None,
) -> bool:
    """Update withdrawal status and optional hashes.

    ``expected_statuses`` is the CAS predicate (#1918), same shape as
    update_deposit_status (#1796): when given, the UPDATE only lands while
    the row still sits in one of those statuses, so a stale writer cannot
    overwrite a state that has already moved on. rowcount 0 -> False.
    """
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    cursor = conn.cursor()

    timestamp_field = None
    # #2922: released_at marks release INTENT — only the releasing-family
    # writes stamp it (same contract as bridge_db_sell's lock statuses).
    # Every other status write used to refresh it, so a 'failed' or
    # 'awaiting_depth' bookkeeping pass reset the release-age grace clock
    # and dragged the row into the committed-since window at the wrong time.
    if status in ("releasing", "releasing_retry", "released"):
        timestamp_field = "released_at"
    elif status == "completed":
        timestamp_field = "completed_at"
    elif status == "refunded":
        timestamp_field = "refunded_at"

    sets = ["status = ?"]
    params: list = [status]
    if timestamp_field:
        # timestamp_field is a hardcoded literal above, never caller input
        sets.append(f"{timestamp_field} = ?")
        params.append(utc_now_iso())
    sets += [
        "eth_tx_hash = COALESCE(?, eth_tx_hash)",
        "refund_tx_hash = COALESCE(?, refund_tx_hash)",
        "error = COALESCE(?, error)",
        "release_nonce = COALESCE(?, release_nonce)",
    ]
    query = f"UPDATE eth_withdrawals SET {', '.join(sets)} WHERE ait_tx_hash = ?"  # nosec
    params += [eth_tx_hash, refund_tx_hash, error, release_nonce, ait_tx_hash]
    if expected_statuses:
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params += list(expected)
    try:
        cursor.execute(query, params)
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def set_withdrawal_refund_intent(
    ait_tx_hash: str,
    refund_tx_hash: str,
    refund_envelope: str,
    expected_statuses: Collection[str] | None = None,
) -> bool:
    """#5011: persist the refund intent — the deterministic envelope hash AND
    the full signed bytes — before the broadcast they belong to.

    Unlike ``update_withdrawal_status`` the pair OVERWRITES: the only writer
    is the nonce-refusal retry inside one submission call, whose earlier
    envelope was definitively refused at admission (never in the mempool,
    can never seal), so replacing it cannot lose a live intent. The status
    is untouched — the row stays in whatever lifecycle state the refund
    lane found it, and the CAS predicate is what proves the lane still
    owns it. rowcount 0 -> False (the row moved on; the broadcast aborts).
    """
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    cursor = conn.cursor()
    query = "UPDATE eth_withdrawals SET refund_tx_hash = ?, refund_envelope = ? WHERE ait_tx_hash = ?"
    params: list = [refund_tx_hash, refund_envelope, ait_tx_hash]
    if expected_statuses:
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params += list(expected)
    try:
        cursor.execute(query, params)
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


# Statuses in which an interrupted refund may be resumed automatically:
# terminal-ish parks and pre-release states only — 'needs_review*' rows are
# operator-owned, and 'refunded' rows are done by definition.
_REFUND_RESUMABLE_STATUSES = ("pending", "insufficient_reserve", "failed", "rejected")


def get_unrefunded_rejected_withdrawals() -> list[dict[str, Any]]:
    """'rejected' rows carrying no refund intent at all — the refund never
    started (#5012/#5027).

    Selection is the exact complement of the resume pass's intent-carrying
    set: the row was ledgered rejected (the refund decision is encoded in
    the row itself — rejection refunds are unconditional above the dust
    floor) but no intent write ever landed, so the broadcast window was
    never entered and finishing can never double-pay. The pass owes these
    rows the depth+canonical proof before anything is signed.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT {_WITHDRAWAL_SELECT_COLS}
        FROM eth_withdrawals
        WHERE status = 'rejected'
          AND (refund_tx_hash IS NULL OR refund_tx_hash = '')
        ORDER BY created_at ASC
        """,  # nosec
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_WITHDRAWAL_KEYS, row, strict=False)) for row in rows]


def get_unrefunded_failed_withdrawals() -> list[dict[str, Any]]:
    """'failed' rows carrying no refund intent — owed a refund whose first
    attempt errored before anything was signed (#5067).

    The transition to 'failed' is itself the proof the release never moved
    value (the same proof the resume pass already relies on for
    intent-carrying 'failed' rows — no additional gate), so the refund
    decision is encoded in the row. The intent-less shape is exactly what
    a pre-signing transient error leaves: retried here rather than parked
    for the operator's manual refund-retry.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT {_WITHDRAWAL_SELECT_COLS}
        FROM eth_withdrawals
        WHERE status = 'failed'
          AND (refund_tx_hash IS NULL OR refund_tx_hash = '')
        ORDER BY created_at ASC
        """,  # nosec
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_WITHDRAWAL_KEYS, row, strict=False)) for row in rows]


# Terminal statuses for payment-shape attribution (#5022): a row in one of
# these can never again be owed a payment, so it never contests the shape
# of an unattributed transfer. Everything else — pre-release states,
# needs_review parks, failed rows awaiting refund, rejected rows whose
# refund is still owed — is "unresolved" for attribution purposes.
_WITHDRAWAL_TERMINAL_STATUSES = frozenset({"completed", "refunded", "orphaned"})


def get_other_eth_tx_hashes(ait_tx_hash: str) -> set[str]:
    """Every eth_tx_hash recorded on a withdrawal row OTHER than the given
    one (#5022).

    A payment hash on this list belongs to another row by ledger evidence —
    an operator scan matching recipient+amount must never take it as proof
    for the row under review.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT eth_tx_hash FROM eth_withdrawals WHERE eth_tx_hash IS NOT NULL AND eth_tx_hash != '' AND ait_tx_hash != ?",  # nosec
        (ait_tx_hash,),
    )
    rows = cursor.fetchall()
    conn.close()
    return {str(r[0]).lower() for r in rows if r[0]}


def get_other_refund_tx_hashes(ait_tx_hash: str) -> set[str]:
    """Every refund_tx_hash recorded on a withdrawal row OTHER than the
    given one (#5022) — the refund-side exclusion set."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT refund_tx_hash FROM eth_withdrawals WHERE refund_tx_hash IS NOT NULL AND refund_tx_hash != '' AND ait_tx_hash != ?",  # nosec
        (ait_tx_hash,),
    )
    rows = cursor.fetchall()
    conn.close()
    return {str(r[0]).lower() for r in rows if r[0]}


def get_unresolved_withdrawals() -> list[dict[str, Any]]:
    """Rows in non-terminal statuses — the shape-attribution contest set
    (#5022). Small table, operator-command use only; shape filtering
    happens in the caller."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _WITHDRAWAL_TERMINAL_STATUSES)
    cursor.execute(
        f"""
        SELECT {_WITHDRAWAL_SELECT_COLS}
        FROM eth_withdrawals
        WHERE status NOT IN ({placeholders})
        """,  # nosec
        tuple(sorted(_WITHDRAWAL_TERMINAL_STATUSES)),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_WITHDRAWAL_KEYS, row, strict=False)) for row in rows]


def get_refund_interrupted_withdrawals() -> list[dict[str, Any]]:
    """Rows carrying a recorded refund intent (hash or envelope) whose
    refund never completed — the resume-pass selection (#5011).

    A row in here was mid-refund when the process stopped or the broadcast
    failed: the intent write only lands inside the refund lane under a CAS
    predicate, so its presence proves the refund decision was already made
    for this row. Finishing exactly that intent can never double-pay.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _REFUND_RESUMABLE_STATUSES)
    cursor.execute(
        f"""
        SELECT {_WITHDRAWAL_SELECT_COLS}
        FROM eth_withdrawals
        WHERE refund_tx_hash IS NOT NULL
          AND status IN ({placeholders})
        ORDER BY created_at ASC
        """,  # nosec
        tuple(_REFUND_RESUMABLE_STATUSES),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_WITHDRAWAL_KEYS, row, strict=False)) for row in rows]


_RELEASE_FAILURE_OUTCOME_LABELS = {
    "completed": "released",
    "refunded": "refunded",
    "failed": "refund_failed",
    "needs_review": "needs_review",
    "needs_review_release": "needs_review",
}


def release_failure_outcome_label(ait_tx_hash: str) -> str:
    """Poll-summary label for the row's actual status after a release
    failure was resolved (#3342) — a refund, a needs_review park, or a
    status another writer owns; never a blanket 'released'."""
    row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    status = (row or {}).get("status")
    return _RELEASE_FAILURE_OUTCOME_LABELS.get(status if isinstance(status, str) else "", "unresolved")


# Withdrawal statuses where the ETH release happened or may have happened —
# the committed-since semantics mirror the sell lane's hash-driven
# committed sum: the cap
# measures ETH that left the wallet, so ambiguous rows count conservatively.
# `pending`/`insufficient_reserve` sent nothing; `failed`/`refunded` proved
# no completed send (only gas at worst) and are excluded.
_WITHDRAWAL_ETH_COMMITTED_STATUSES = (
    "releasing",
    "releasing_retry",
    "released",
    "needs_review",
    "needs_review_release",
    "completed",
)


def get_withdrawal_eth_committed_since(since_iso: str) -> Decimal:
    """Sum of ETH released (or possibly released) by withdrawals since a
    timestamp — the withdrawal lane's contribution to the release windows
    surfaced by GET /v1/bridge/float (CLI-5)."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        placeholders = ", ".join("?" for _ in _WITHDRAWAL_ETH_COMMITTED_STATUSES)
        # placeholders are literal '?' generated from _WITHDRAWAL_ETH_COMMITTED_STATUSES; all values bound
        cursor.execute(
            f"""SELECT amount_eth FROM eth_withdrawals
                WHERE status IN ({placeholders})
                  AND released_at >= ?""",  # nosec
            (*_WITHDRAWAL_ETH_COMMITTED_STATUSES, since_iso),
        )
        total = Decimal(0)
        for (amount,) in cursor.fetchall():
            if amount is not None:
                total += amount if isinstance(amount, Decimal) else Decimal(str(amount))
    finally:
        conn.close()
    return total


# ---------------------------------------------------------------------------
# ETH-14 — operator release-retry attempts
# ---------------------------------------------------------------------------


def record_release_attempt(ait_tx_hash: str, resolved_by: str, operator_note: str | None) -> int:
    """Register an operator release attempt BEFORE the send is signed.

    Bumps ``retry_count`` on the withdrawal row and inserts the attempt
    record carrying who asked and why. Returns the attempt id — the caller
    fills in ``eth_tx_hash``/``release_nonce``/``outcome`` afterwards via
    :func:`update_release_attempt`.
    """
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE eth_withdrawals SET retry_count = COALESCE(retry_count, 0) + 1 WHERE ait_tx_hash = ?",
            (ait_tx_hash,),
        )
        cursor.execute(
            """
            INSERT INTO eth_withdrawal_release_attempts
                (ait_tx_hash, resolved_by, resolved_at, operator_note)
            VALUES (?, ?, ?, ?)
            """,
            (ait_tx_hash, resolved_by, utc_now_iso(), operator_note),
        )
        attempt_id = int(cursor.lastrowid or 0)
        conn.commit()
    finally:
        conn.close()
    return attempt_id


def update_release_attempt(
    attempt_id: int,
    *,
    eth_tx_hash: str | None = None,
    release_nonce: int | None = None,
    outcome: str | None = None,
) -> bool:
    """Fill in an attempt row with the produced hash/nonce and its outcome."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE eth_withdrawal_release_attempts
            SET eth_tx_hash = COALESCE(?, eth_tx_hash),
                release_nonce = COALESCE(?, release_nonce),
                outcome = COALESCE(?, outcome)
            WHERE id = ?
            """,
            (eth_tx_hash, release_nonce, outcome, attempt_id),
        )
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def get_release_attempts(ait_tx_hash: str) -> list[dict[str, Any]]:
    """All recorded release attempts for a withdrawal, oldest first."""
    ait_tx_hash = _canon_tx_hash(ait_tx_hash)  # #3341
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, ait_tx_hash, eth_tx_hash, release_nonce, resolved_by,
                   resolved_at, operator_note, outcome
            FROM eth_withdrawal_release_attempts
            WHERE ait_tx_hash = ?
            ORDER BY id ASC
            """,
            (ait_tx_hash,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    keys = [
        "id",
        "ait_tx_hash",
        "eth_tx_hash",
        "release_nonce",
        "resolved_by",
        "resolved_at",
        "operator_note",
        "outcome",
    ]
    return [dict(zip(keys, row, strict=False)) for row in rows]


_WITHDRAW_SCAN_CURSOR_KEY = "withdraw_scan_before_id"


def get_withdraw_scan_cursor() -> int | None:
    """The deepest ``before_id`` the BRIDGE_WITHDRAW scan still owes, or None
    when the scan is caught up (#2918/AUDIT-MONEY-69)."""
    conn = _connect_db()
    try:
        row = conn.execute(
            "SELECT value FROM bridge_monitor_state WHERE key = ?",
            (_WITHDRAW_SCAN_CURSOR_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def set_withdraw_scan_cursor(cursor: int | None) -> None:
    """Persist (or clear, when None) the withdraw scan's resume point.

    #4497: read-then-write like the other monitor-state setters — sqlite has
    no write avoidance, so an unconditional INSERT OR REPLACE of the same
    value still dirtied pages and fed WAL churn every poll.
    """
    conn = _connect_db()
    try:
        row = conn.execute(
            "SELECT value FROM bridge_monitor_state WHERE key = ?",
            (_WITHDRAW_SCAN_CURSOR_KEY,),
        ).fetchone()
        current = row[0] if row else None
        target = None if cursor is None else str(cursor)
        if current == target:
            return
        if cursor is None:
            conn.execute(
                "DELETE FROM bridge_monitor_state WHERE key = ?",
                (_WITHDRAW_SCAN_CURSOR_KEY,),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO bridge_monitor_state (key, value) VALUES (?, ?)",
                (_WITHDRAW_SCAN_CURSOR_KEY, str(cursor)),
            )
        conn.commit()
    finally:
        conn.close()
