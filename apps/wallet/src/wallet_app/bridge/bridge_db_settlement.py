"""ETH-8 exchange trade settlement ledger and monitor marks.

Split out of ``bridge_db.py`` (pure code motion): ``exchange_settlements``
(the authoritative exchange-trade state machine), its float reserve /
committed-since sums, and the monitor-private ``exchange_monitor_marks``
dedupe table. Connection handling, ``DB_PATH`` and the schema live in
``bridge_db`` — helpers are imported back from that module so a monkeypatched
``bridge_db.DB_PATH`` keeps applying here.
"""

import json
import sqlite3
from collections.abc import Collection
from decimal import Decimal
from typing import Any

from wallet_app.utc_time import utc_now_iso

from .bridge_db import _connect_db


# ---------------------------------------------------------------------------
# ETH-8 phase 3 (dark): exchange trade settlement ledger
#
# Mirror of the sell-lock discipline for exchange trades: every state change
# goes through update_exchange_settlement (no raw UPDATEs elsewhere), sweep
# intents (escrow_out_nonce + escrow_out_tx) persist before broadcast, and a
# broadcast hash is never terminal proof — sealed chain state decides.
# ---------------------------------------------------------------------------

# Full settlement vocabulary — kept identical to _SETTLEMENT_STATES in
# apps/exchange/simple_exchange/db.py; a parity test in
# apps/wallet/tests/test_exchange_settlement_db.py pins the two together.
_EXCHANGE_SETTLEMENT_STATUSES = frozenset(
    {
        "locked",
        "releasing",
        "released",
        "settling",
        "refunding",
        "refund_pending",
        "queued_reserve",
        "queued_fee_settle",
        "queued_fee_refund",
        "needs_review",
        "needs_review_sweep",
        "settled",
        "refunded",
        "failed",
    }
)

# Statuses still in motion — the settlement monitor's worklist. Mirrors
# _SELL_OPEN_STATUSES; needs_review_sweep stays listed (unresolved) but the
# router never auto-processes it.
_EXCHANGE_SETTLEMENT_OPEN_STATUSES = (
    "locked",
    "releasing",
    "released",
    "settling",
    "refunding",
    "refund_pending",
    "queued_reserve",
    "queued_fee_settle",
    "queued_fee_refund",
    "needs_review",
    "needs_review_sweep",
)

# At most one escrow sweep is in flight per escrow account, across sell
# locks AND exchange settlements — they share one nonce space. Both sides
# must union these statuses with the other table's before any broadcast.
_EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES = ("settling", "refunding")

# Settlement statuses whose ETH release is still owed or undecidable — they
# reserve bridge float so withdrawals/sells cannot spend it underneath.
_EXCHANGE_SETTLEMENT_RESERVE_STATUSES = (
    "locked",
    "releasing",
    "needs_review",
    "queued_reserve",
)


def insert_exchange_settlement(
    kind: str,
    ref_id: int,
    *,
    buy_order_id: int | None = None,
    sell_order_id: int | None = None,
    buyer_address: str | None = None,
    seller_address: str | None = None,
    seller_eth_address: str | None = None,
    amount_ait: Decimal | None = None,
    eth_amount: Decimal | None = None,
    fee_ait: Decimal | None = None,
    lock_tx_hash: str | None = None,
    status: str = "locked",
    error: str | None = None,
) -> str | None:
    """Record a settlement for a trade (or an order refund). Returns the new
    row id, or None when (kind, ref_id) already exists — the UNIQUE pair
    makes a second settlement row for one trade structurally impossible.
    The id is a full uuid4: the old 8-hex prefix made a primary-key
    collision birthday-reachable (~1% by ~9k rows) and OR IGNORE reported
    it as a dedupe, parking a false operator-refund row ahead of the real
    one (#3378). ON CONFLICT names the (kind, ref_id) arbiter explicitly —
    a PK/NOT NULL/CHECK violation raises instead of looking like a dedupe.
    kind is still validated in Python so a caller bug fails before the DB.
    ``status``/``error`` let a caller insert a born-terminal row in the
    same statement (#3374) — a parked row must never exist as 'locked'
    for even one commit."""
    if kind not in ("trade", "order_refund"):
        raise ValueError(f"unknown settlement kind: {kind!r}")
    import uuid

    settlement_id = f"exs_{uuid.uuid4().hex}"
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO exchange_settlements (
            id, kind, ref_id, buy_order_id, sell_order_id,
            buyer_address, seller_address, seller_eth_address,
            amount_ait, eth_amount, fee_ait, status, created_at, lock_tx_hash, error
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kind, ref_id) DO NOTHING
        """,
        (
            settlement_id,
            kind,
            ref_id,
            buy_order_id,
            sell_order_id,
            buyer_address,
            seller_address,
            seller_eth_address,
            amount_ait,
            eth_amount,
            fee_ait,
            status,
            utc_now_iso(),
            lock_tx_hash,
            error,
        ),
    )
    conn.commit()
    inserted = cursor.rowcount > 0
    conn.close()
    return settlement_id if inserted else None


def insert_order_refund_with_lock_mark(
    ref_id: int,
    *,
    seller_address: str | None,
    amount_ait: Decimal,
    fee_ait: Decimal,
    lock_tx_hash: str,
    mark: str,
    mark_detail: str | None = None,
) -> str | None:
    """Insert an ``order_refund`` settlement row AND its ``lock:<hash>``
    monitor mark in ONE transaction (#3364).

    The exchange scan's per-lock dedupe mark used to commit separately
    after the refund row — a failed mark write (busy timeout, I/O error,
    kill between commits) made the next scan insert a SECOND order_refund
    row for the same owner lock via the lock-keyed fallback, and the
    driver refunded both. Row+mark now commit atomically; the caller's
    later ``insert_monitor_mark`` is an INSERT OR IGNORE no-op. Returns
    the settlement id, or None on a (kind, ref_id) dedupe."""
    import uuid

    settlement_id = f"exs_{uuid.uuid4().hex}"
    conn = _connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO exchange_settlements (
                id, kind, ref_id, buy_order_id, sell_order_id,
                buyer_address, seller_address, seller_eth_address,
                amount_ait, eth_amount, fee_ait, status, created_at, lock_tx_hash
            )
            VALUES (?, 'order_refund', ?, NULL, NULL, NULL, ?, NULL, ?, NULL, ?, 'locked', ?, ?)
            ON CONFLICT(kind, ref_id) DO NOTHING
            """,
            (
                settlement_id,
                ref_id,
                seller_address,
                amount_ait,
                fee_ait,
                utc_now_iso(),
                lock_tx_hash,
            ),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            return None
        cursor.execute(
            "INSERT OR IGNORE INTO exchange_monitor_marks (mark, detail, outcome) VALUES (?, ?, ?)",
            (mark, mark_detail, "refunding"),
        )
        conn.commit()
        return settlement_id
    finally:
        conn.close()


def find_order_refund_by_lock_tx_hash(tx_hash: str) -> dict[str, Any] | None:
    """The ``order_refund`` settlement anchored on this lock, if any.

    The lock_tx_hash match is normalized — case- and 0x-insensitive —
    because trade rows store the exchange's lowercase spelling while
    order_refund rows carry the RPC wire form (#3364)."""
    ref = str(tx_hash).strip()
    bare = ref[2:] if ref[:2].lower() == "0x" else f"0x{ref}"
    hash_candidates = sorted({ref.lower(), bare.lower()})
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # column list is a hardcoded constant; values bound
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements "  # nosec
        f"WHERE kind = 'order_refund' AND LOWER(lock_tx_hash) IN ({', '.join('?' for _ in hash_candidates)}) "
        "ORDER BY created_at LIMIT 1",
        hash_candidates,
    )
    row = cursor.fetchone()
    conn.close()
    return _row_to_settlement(row, _SETTLEMENT_SELECT_COLS)


def _row_to_settlement(row: tuple | None, columns: list[str]) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(zip(columns, row, strict=True))


_SETTLEMENT_SELECT_COLS = [
    "id",
    "kind",
    "ref_id",
    "buy_order_id",
    "sell_order_id",
    "buyer_address",
    "seller_address",
    "seller_eth_address",
    "amount_ait",
    "eth_amount",
    "fee_ait",
    "status",
    "eth_tx_hash",
    "release_nonce",
    "settle_ait_tx_hash",
    "settle_fee_tx_hash",
    "refund_tx_hash",
    "escrow_out_nonce",
    "escrow_out_tx",
    "error",
    "created_at",
    "released_at",
    "settled_at",
    "refunded_at",
    "lock_tx_hash",
    "sweep_rebroadcasts",
    "sweep_last_height",
    "resolved_by",
    "resolved_at",
    "operator_note",
    "first_release_scan",
    "first_release_scan_at",
]


def get_exchange_settlement(kind: str, ref_id: int) -> dict[str, Any] | None:
    """One settlement row by its (kind, ref_id) key."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # column list is a hardcoded constant
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements WHERE kind = ? AND ref_id = ?",  # nosec
        (kind, ref_id),
    )
    row = cursor.fetchone()
    conn.close()
    return _row_to_settlement(row, _SETTLEMENT_SELECT_COLS)


def get_open_exchange_settlements() -> list[dict[str, Any]]:
    """All settlement rows the monitor still has to drive."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _EXCHANGE_SETTLEMENT_OPEN_STATUSES)
    cursor.execute(
        # placeholders are literal '?' generated from the constant; values bound
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements WHERE status IN ({placeholders}) ORDER BY created_at",  # nosec
        _EXCHANGE_SETTLEMENT_OPEN_STATUSES,
    )
    rows = cursor.fetchall()
    conn.close()
    return [s for r in rows if (s := _row_to_settlement(r, _SETTLEMENT_SELECT_COLS)) is not None]


def get_exchange_inflight_sweep(exclude_id: str | None = None) -> dict[str, Any] | None:
    """The single in-flight exchange escrow sweep (settling/refunding), if any.

    ``exclude_id`` (#3371) skips one row *in SQL* — the old caller-side
    ``LIMIT 1`` + compare could return the excluded row itself and mask a
    SECOND in-flight settlement (the leg-2 residual the audit noted)."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES)
    sql = (
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements "  # nosec
        f"WHERE status IN ({placeholders})"
    )
    params: list[Any] = list(_EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES)
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    sql += " LIMIT 1"
    cursor.execute(sql, params)
    row = cursor.fetchone()
    conn.close()
    return _row_to_settlement(row, _SETTLEMENT_SELECT_COLS)


def get_exchange_pending_eth_reserve(exclude_id: str | None = None) -> Decimal:
    """ETH owed by open exchange settlements — counted against the shared
    bridge float alongside withdrawals and sell locks. Rows are summed as
    Decimal in Python: SQL SUM() would run the NUMERIC column through float
    arithmetic before the Decimal converter ever saw it.

    ``exclude_id`` (#2894) lets a release pass discount its own row —
    same double-count rationale as get_sell_pending_eth_reserve."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _EXCHANGE_SETTLEMENT_RESERVE_STATUSES)
    sql = (
        # same literal-placeholder pattern
        f"SELECT eth_amount FROM exchange_settlements WHERE status IN ({placeholders})"  # nosec
    )
    params: tuple = _EXCHANGE_SETTLEMENT_RESERVE_STATUSES
    if exclude_id is not None:
        sql += " AND id != ?"
        params = (*params, exclude_id)
    cursor.execute(sql, params)
    total = Decimal(0)
    for (amount,) in cursor.fetchall():
        if amount is not None:
            total += amount if isinstance(amount, Decimal) else Decimal(str(amount))
    conn.close()
    return total


# Statuses that prove the ETH release never left the wallet — the refund
# spine is only entered on positive not_sent proof (or on pre-release
# paths that never recorded a hash, already excluded by the eth_tx_hash
# predicate). Every other status with a recorded release hash counts:
# 'releasing'/'released'/'settling'/'settled'/'queued_fee_settle' may have
# paid, 'needs_review'/'needs_review_release'/'written_off' are ambiguous
# and count conservatively (AUDIT-WALLET-SELL-DAILY-CAP-ACCOUNTING-DRIFT-1
# — same fix as the sell lane's get_sell_eth_committed_since).
_EXCHANGE_ETH_PROVEN_ABSENT_STATUSES = frozenset({"refund_pending", "refunding", "refunded", "queued_fee_refund", "failed"})


def _exchange_sweep_blob_is_refund(escrow_out_tx: Any, buyer_address: Any, seller_address: Any) -> bool:
    """True only when the stored sweep intent is definitively a REFUND —
    mirrors exchange_settlement_admin._sweep_lane: payload.reason records
    the signing-time status ('released'/'settling'/'queued_fee_settle' =
    settle; the refund spine statuses = refund); with no usable reason the
    recipient matching the seller's AIT address means refund. Missing or
    unparseable blobs return False (counted — conservative)."""
    if not escrow_out_tx:
        return False
    try:
        tx = json.loads(str(escrow_out_tx))
    except (RecursionError, ValueError):
        return False
    if not isinstance(tx, dict):
        return False
    payload = tx.get("payload")
    reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
    if reason in ("released", "settling", "queued_fee_settle"):
        return False
    if reason in ("refund_pending", "refunding", "queued_fee_refund", "locked"):
        return True
    to = str(tx.get("to") or "").lower()
    seller = str(seller_address or "").lower()
    return bool(to and seller and to == seller)


def get_exchange_eth_tx_hashes() -> set[str]:
    """Every eth_tx_hash recorded on an exchange settlement row (#5022) —
    the exchange lane pays out of the same bridge wallet."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT eth_tx_hash FROM exchange_settlements WHERE eth_tx_hash IS NOT NULL AND eth_tx_hash != ''",  # nosec
    )
    rows = cursor.fetchall()
    conn.close()
    return {str(r[0]).lower() for r in rows if r[0]}


def exchange_trade_ids_in_eth_reserve() -> set[int]:
    """ref_ids (trade ids) of ``kind='trade'`` settlements currently inside
    the ETH reserve (#3367).

    The exchange-side committed-trades sum must skip these — their buyer
    ETH is already counted by ``get_exchange_pending_eth_reserve`` and
    summing the trades mirror on top would double-reserve the same ETH.
    ``order_refund`` rows carry no eth_amount and are excluded by kind."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _EXCHANGE_SETTLEMENT_RESERVE_STATUSES)
    # placeholders are literal '?' generated from the constant; values bound
    cursor.execute(
        f"SELECT DISTINCT ref_id FROM exchange_settlements WHERE kind = 'trade' AND status IN ({placeholders})",  # nosec
        _EXCHANGE_SETTLEMENT_RESERVE_STATUSES,
    )
    ids = {int(r[0]) for r in cursor.fetchall()}
    conn.close()
    return ids


# Settlement statuses where the ETH release happened or may have happened —
# mirrors _SELL_ETH_COMMITTED_STATUSES with the settlement-only
# `needs_review_release` added. `refund_pending`/`queued_fee_refund` proved
# no ETH left; `refunded`/`failed` are terminal-unpaid.
_EXCHANGE_ETH_COMMITTED_STATUSES = (
    "releasing",
    "released",
    "settling",
    "settled",
    "needs_review",
    "needs_review_release",
    "needs_review_sweep",
    "queued_fee_settle",
)


def get_exchange_eth_committed_since(since_iso: str) -> Decimal:
    """Sum of ETH released (or possibly released) by exchange settlements
    since a timestamp — the settlement lane's contribution to the release
    windows surfaced by GET /v1/bridge/float (CLI-5) and the exchange
    lane's daily-cap basis. Same hash-driven predicate as the sell lane:
    a recorded ``eth_tx_hash`` means a release was signed; only statuses
    proving it never landed (or a definitively-refund sweep blob on the
    lane-ambiguous 'needs_review_sweep') drop the row."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT status, eth_amount, escrow_out_tx, buyer_address, seller_address
           FROM exchange_settlements
           WHERE eth_tx_hash IS NOT NULL AND released_at >= ?""",
        (since_iso,),
    )
    total = Decimal(0)
    for status, amount, blob, buyer, seller in cursor.fetchall():
        if status in _EXCHANGE_ETH_PROVEN_ABSENT_STATUSES:
            continue
        if status == "needs_review_sweep" and _exchange_sweep_blob_is_refund(blob, buyer, seller):
            continue
        if amount is not None:
            total += amount if isinstance(amount, Decimal) else Decimal(str(amount))
    conn.close()
    return total


def list_exchange_settlements(
    status: str | None = None,
    kind: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Exchange-settlement rows for the /v1/bridge/settlements read route
    (CLI-1) — newest first, optionally filtered by kind and status."""
    clauses = []
    params: list[Any] = []
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # column list/keywords are literals; every value is bound
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements{where}"  # nosec
        " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    rows = cursor.fetchall()
    conn.close()
    return [s for r in rows if (s := _row_to_settlement(r, _SETTLEMENT_SELECT_COLS)) is not None]


def find_exchange_settlements(ref: str) -> list[dict[str, Any]]:
    """Settlement rows matching an operator-facing reference — the row id
    (``exs_…``) or the inbound ``lock_tx_hash`` anchor (#3114). More than
    one hit means the caller must disambiguate; the admin refuses."""
    # #3380: the lock_tx_hash anchor is matched case-insensitively and
    # tolerant of the 0x prefix — trade rows store the exchange's lowercase
    # spelling while order_refund rows carry the RPC wire form, and an
    # operator pasting either spelling must find the row.
    ref = ref.strip()
    bare = ref[2:] if ref[:2].lower() == "0x" else f"0x{ref}"
    hash_candidates = {ref.lower(), bare.lower()}
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # column list is a hardcoded constant; values bound
        f"SELECT {', '.join(_SETTLEMENT_SELECT_COLS)} FROM exchange_settlements "  # nosec
        f"WHERE id = ? OR LOWER(lock_tx_hash) IN ({', '.join('?' for _ in hash_candidates)})",
        (ref, *sorted(hash_candidates)),
    )
    rows = cursor.fetchall()
    conn.close()
    return [s for r in rows if (s := _row_to_settlement(r, _SETTLEMENT_SELECT_COLS)) is not None]


def update_exchange_settlement(
    settlement_id: str,
    status: str,
    *,
    eth_tx_hash: str | None = None,
    release_nonce: int | None = None,
    settle_ait_tx_hash: str | None = None,
    settle_fee_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    escrow_out_nonce: int | None = None,
    escrow_out_tx: str | None = None,
    sweep_rebroadcasts: int | None = None,
    sweep_last_height: int | None = None,
    error: str | None = None,
    resolved_by: str | None = None,
    resolved_at: str | None = None,
    operator_note: str | None = None,
    first_release_scan: str | None = None,
    expected_statuses: Collection[str] | None = None,
    clear_error: bool = False,
    clear_escrow_intent: bool = False,
) -> bool:
    """Update a settlement row's status and optional lifecycle fields.

    The only permitted write path for exchange_settlements — mirrors
    update_sell_lock_status: the status drives the lifecycle timestamp and
    every field writes via COALESCE so a NULL argument never blanks a
    recorded hash or nonce. Forward-only/no-rewrite discipline is enforced
    by the monitor and the mirror endpoint above this layer, like sell locks.
    status is validated against the full vocabulary in Python: the table
    carries no CHECK on this column, so a typo'd status would otherwise
    silently park the row outside every worklist.

    ``expected_statuses`` is the CAS predicate (#1918), same shape as
    update_deposit_status (#1796): when given, the UPDATE only lands while
    the row still sits in one of those statuses. rowcount 0 -> False.
    An EMPTY collection is a caller bug, not "no CAS" — it raises
    ValueError rather than silently disabling the guard (#3380).

    ``clear_error`` (#3380) is the explicit clear COALESCE cannot express:
    a recovered/settled row must not keep its last error forever. It is
    mutually exclusive with ``error`` — pass one or the other.

    ``clear_escrow_intent`` (#3365) NULLs ``escrow_out_nonce`` and
    ``escrow_out_tx`` — the same COALESCE blind spot for the persisted
    sweep intent. The admin ``redrive`` verb uses it after proving the
    old intent dead so the monitor signs a fresh one; callers may not
    combine it with ``escrow_out_nonce``/``escrow_out_tx`` arguments.
    """
    if status not in _EXCHANGE_SETTLEMENT_STATUSES:
        raise ValueError(f"unknown settlement status: {status!r}")
    if clear_error and error is not None:
        raise ValueError("clear_error and error are mutually exclusive")
    if clear_escrow_intent and (escrow_out_nonce is not None or escrow_out_tx is not None):
        raise ValueError("clear_escrow_intent cannot be combined with escrow_out_nonce/escrow_out_tx")
    if expected_statuses is not None and not expected_statuses:
        raise ValueError("expected_statuses must be non-empty when given — an empty set would disable the CAS")
    conn = _connect_db()
    try:
        rows_affected = _apply_exchange_settlement_update(
            conn,
            settlement_id,
            status,
            eth_tx_hash=eth_tx_hash,
            release_nonce=release_nonce,
            settle_ait_tx_hash=settle_ait_tx_hash,
            settle_fee_tx_hash=settle_fee_tx_hash,
            refund_tx_hash=refund_tx_hash,
            escrow_out_nonce=escrow_out_nonce,
            escrow_out_tx=escrow_out_tx,
            sweep_rebroadcasts=sweep_rebroadcasts,
            sweep_last_height=sweep_last_height,
            error=error,
            resolved_by=resolved_by,
            resolved_at=resolved_at,
            operator_note=operator_note,
            first_release_scan=first_release_scan,
            expected_statuses=expected_statuses,
            clear_error=clear_error,
            clear_escrow_intent=clear_escrow_intent,
        )
        conn.commit()
        return rows_affected > 0
    finally:
        conn.close()


def _apply_exchange_settlement_update(
    conn: sqlite3.Connection,
    settlement_id: str,
    status: str,
    *,
    eth_tx_hash: str | None = None,
    release_nonce: int | None = None,
    settle_ait_tx_hash: str | None = None,
    settle_fee_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    escrow_out_nonce: int | None = None,
    escrow_out_tx: str | None = None,
    sweep_rebroadcasts: int | None = None,
    sweep_last_height: int | None = None,
    error: str | None = None,
    resolved_by: str | None = None,
    resolved_at: str | None = None,
    operator_note: str | None = None,
    first_release_scan: str | None = None,
    expected_statuses: Collection[str] | None = None,
    clear_error: bool = False,
    clear_escrow_intent: bool = False,
) -> int:
    """The UPDATE half of update_exchange_settlement on an already-open
    connection — the caller owns the transaction boundary so a guarded
    resolve can run the inflight check and the write atomically (#3371).
    Returns cursor.rowcount."""
    if clear_error and error is not None:
        raise ValueError("clear_error and error are mutually exclusive")
    if clear_escrow_intent and (escrow_out_nonce is not None or escrow_out_tx is not None):
        raise ValueError("clear_escrow_intent cannot be combined with escrow_out_nonce/escrow_out_tx")
    timestamp_field = None
    if status in ("releasing", "released"):
        timestamp_field = "released_at"
    elif status == "settled":
        timestamp_field = "settled_at"
    elif status == "refunded":
        timestamp_field = "refunded_at"

    if timestamp_field:
        # timestamp_field is a hardcoded literal above, never caller input.
        # #3352: lifecycle stamps are first-write-wins — a same-status
        # rewrite or a re-driven lane must not re-stamp released_at, or the
        # 24h committed-since window restarts on every touch.
        query = f"""
            UPDATE exchange_settlements
            SET status = ?, {timestamp_field} = COALESCE({timestamp_field}, ?),
                eth_tx_hash = COALESCE(?, eth_tx_hash),
                release_nonce = COALESCE(?, release_nonce),
                settle_ait_tx_hash = COALESCE(?, settle_ait_tx_hash),
                settle_fee_tx_hash = COALESCE(?, settle_fee_tx_hash),
                refund_tx_hash = COALESCE(?, refund_tx_hash),
                escrow_out_nonce = CASE WHEN ? THEN NULL ELSE COALESCE(?, escrow_out_nonce) END,
                escrow_out_tx = CASE WHEN ? THEN NULL ELSE COALESCE(?, escrow_out_tx) END,
                sweep_rebroadcasts = COALESCE(?, sweep_rebroadcasts),
                sweep_last_height = COALESCE(?, sweep_last_height),
                error = CASE WHEN ? THEN NULL ELSE COALESCE(?, error) END,
                resolved_by = COALESCE(?, resolved_by),
                resolved_at = COALESCE(?, resolved_at),
                operator_note = COALESCE(?, operator_note),
                first_release_scan = COALESCE(?, first_release_scan),
                first_release_scan_at = COALESCE(?, first_release_scan_at)
            WHERE id = ?
        """  # nosec
        params: tuple = (
            status,
            utc_now_iso(),
            eth_tx_hash,
            release_nonce,
            settle_ait_tx_hash,
            settle_fee_tx_hash,
            refund_tx_hash,
            1 if clear_escrow_intent else 0,
            escrow_out_nonce,
            1 if clear_escrow_intent else 0,
            escrow_out_tx,
            sweep_rebroadcasts,
            sweep_last_height,
            1 if clear_error else 0,
            error,
            resolved_by,
            resolved_at,
            operator_note,
            first_release_scan,
            # #5243: the attestation stamp derives in the db layer — every
            # verdict write re-stamps; a None write keeps both untouched.
            utc_now_iso() if first_release_scan is not None else None,
            settlement_id,
        )
    else:
        query = """
            UPDATE exchange_settlements
            SET status = ?,
                eth_tx_hash = COALESCE(?, eth_tx_hash),
                release_nonce = COALESCE(?, release_nonce),
                settle_ait_tx_hash = COALESCE(?, settle_ait_tx_hash),
                settle_fee_tx_hash = COALESCE(?, settle_fee_tx_hash),
                refund_tx_hash = COALESCE(?, refund_tx_hash),
                escrow_out_nonce = CASE WHEN ? THEN NULL ELSE COALESCE(?, escrow_out_nonce) END,
                escrow_out_tx = CASE WHEN ? THEN NULL ELSE COALESCE(?, escrow_out_tx) END,
                sweep_rebroadcasts = COALESCE(?, sweep_rebroadcasts),
                sweep_last_height = COALESCE(?, sweep_last_height),
                error = CASE WHEN ? THEN NULL ELSE COALESCE(?, error) END,
                resolved_by = COALESCE(?, resolved_by),
                resolved_at = COALESCE(?, resolved_at),
                operator_note = COALESCE(?, operator_note),
                first_release_scan = COALESCE(?, first_release_scan),
                first_release_scan_at = COALESCE(?, first_release_scan_at)
            WHERE id = ?
        """
        params = (
            status,
            eth_tx_hash,
            release_nonce,
            settle_ait_tx_hash,
            settle_fee_tx_hash,
            refund_tx_hash,
            1 if clear_escrow_intent else 0,
            escrow_out_nonce,
            1 if clear_escrow_intent else 0,
            escrow_out_tx,
            sweep_rebroadcasts,
            sweep_last_height,
            1 if clear_error else 0,
            error,
            resolved_by,
            resolved_at,
            operator_note,
            first_release_scan,
            # #5243: the attestation stamp derives in the db layer — every
            # verdict write re-stamps; a None write keeps both untouched.
            utc_now_iso() if first_release_scan is not None else None,
            settlement_id,
        )
    if expected_statuses is not None:
        # Both query variants end `WHERE id = ?`; the CAS clause appends
        # after it. Placeholders are literal '?' per expected value.
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params = (*params, *expected)
    cursor = conn.execute(query, params)
    return cursor.rowcount


def _escrow_inflight_blocker(conn: sqlite3.Connection, exclude_settlement_id: str | None = None) -> dict[str, Any] | None:
    """First in-flight escrow sweep across BOTH tables — exchange
    settling/refunding rows plus bridge_sell_locks settling/refunding —
    or None (#3371). Both tables live in this DB file and draw nonces
    from the same escrow account, so the union is the monitor's
    serialization domain; ``exclude_settlement_id`` skips the row being
    resolved (it may itself sit in an in-flight status)."""
    statuses = _EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES
    placeholders = ", ".join("?" for _ in statuses)
    sql = (
        f"SELECT 'exchange' AS lane, id AS ref, status FROM exchange_settlements "  # nosec
        f"WHERE status IN ({placeholders})"
    )
    params: list[Any] = list(statuses)
    if exclude_settlement_id is not None:
        sql += " AND id != ?"
        params.append(exclude_settlement_id)
    sql += " LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    if row is not None:
        return {"lane": row[0], "id": row[1], "status": row[2]}
    # bridge_sell_locks shares the settling/refunding inflight vocabulary —
    # same statuses, different table (get_sell_inflight_sweep's domain).
    row = conn.execute(
        f"SELECT 'sell' AS lane, ait_tx_hash AS ref, status FROM bridge_sell_locks "  # nosec
        f"WHERE status IN ({placeholders}) LIMIT 1",
        statuses,
    ).fetchone()
    if row is not None:
        return {"lane": row[0], "id": row[1], "status": row[2]}
    return None


def exchange_escrow_inflight_blocker(exclude_settlement_id: str | None = None) -> dict[str, Any] | None:
    """Read-only two-table inflight union for admin dry-runs (#3371) —
    the same domain the monitor's ``_inflight_sweep`` serializes on."""
    conn = _connect_db()
    try:
        return _escrow_inflight_blocker(conn, exclude_settlement_id)
    finally:
        conn.close()


def update_exchange_settlement_inflight_guarded(
    settlement_id: str,
    status: str,
    *,
    expected_statuses: Collection[str],
    **fields: Any,
) -> tuple[str, dict[str, Any] | None]:
    """Atomic write into an in-flight sweep status for the exchange lane
    (#5017) — the service-facing twin of ``resolve_exchange_settlement_guarded``
    (#3371, the operator path): same ``BEGIN IMMEDIATE`` serialization, same
    two-table union check inside the write, no operator audit fields.

    Returns ``("ok", None)`` on write, ``("inflight", blocker)`` when
    another sweep holds the lane, ``("cas_lost", None)`` when the row moved."""
    if status not in _EXCHANGE_SETTLEMENT_STATUSES:
        raise ValueError(f"unknown settlement status: {status!r}")
    if not expected_statuses:
        raise ValueError("expected_statuses must be non-empty — an empty set would disable the CAS")
    conn = _connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        blocker = _escrow_inflight_blocker(conn, settlement_id)
        if blocker is not None:
            conn.rollback()
            return "inflight", blocker
        rows_affected = _apply_exchange_settlement_update(
            conn, settlement_id, status, expected_statuses=expected_statuses, **fields
        )
        if rows_affected == 0:
            conn.rollback()
            return "cas_lost", None
        conn.commit()
        return "ok", None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def resolve_exchange_settlement_guarded(
    settlement_id: str,
    status: str,
    *,
    expected_statuses: Collection[str],
    sweep_rebroadcasts: int | None = None,
    clear_escrow_intent: bool = False,
    error: str | None = None,
    resolved_by: str | None = None,
    resolved_at: str | None = None,
    operator_note: str | None = None,
    first_release_scan: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Atomic operator resolve into an in-flight sweep status (#3371).

    ``BEGIN IMMEDIATE`` serializes against every other bridge.db writer —
    the monitor's status writes included — so the inflight check and the
    CAS write cannot interleave with a sweep starting on either lane.
    Inside the transaction the two-table union (the monitor's
    serialization domain) is checked; the write lands only when no
    escrow sweep is in flight.

    Returns ``("ok", None)`` on write, ``("inflight", blocker)`` when
    another sweep holds the lane (blocker carries lane/id/status for the
    refusal message), ``("cas_lost", None)`` when the row moved."""
    if status not in _EXCHANGE_SETTLEMENT_STATUSES:
        raise ValueError(f"unknown settlement status: {status!r}")
    if not expected_statuses:
        raise ValueError("expected_statuses must be non-empty — an empty set would disable the CAS")
    conn = _connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        blocker = _escrow_inflight_blocker(conn, settlement_id)
        if blocker is not None:
            conn.rollback()
            return "inflight", blocker
        rowcount = _apply_exchange_settlement_update(
            conn,
            settlement_id,
            status,
            sweep_rebroadcasts=sweep_rebroadcasts,
            clear_escrow_intent=clear_escrow_intent,
            error=error,
            resolved_by=resolved_by,
            resolved_at=resolved_at,
            operator_note=operator_note,
            first_release_scan=first_release_scan,
            expected_statuses=expected_statuses,
        )
        if rowcount == 0:
            conn.rollback()
            return "cas_lost", None
        conn.commit()
        return "ok", None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def insert_monitor_mark(mark: str, detail: str | None = None, outcome: str | None = None) -> bool:
    """Record a processed chain artifact (``lock:<ait_tx_hash>`` /
    ``credit:<eth_tx_hash>``). Returns False when the mark already exists —
    the PK dedupe is the monitor's whole restart-safe "have I seen this"
    test."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR IGNORE INTO exchange_monitor_marks (mark, detail, outcome) VALUES (?, ?, ?)",
        (mark, detail, outcome),
    )
    conn.commit()
    inserted = cursor.rowcount > 0
    conn.close()
    return inserted


def delete_monitor_mark(mark: str) -> bool:
    """Remove a monitor mark so the owning scan re-processes the artifact
    on its next poll (#3369 admin redrive). Returns True when a row was
    deleted."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM exchange_monitor_marks WHERE mark = ?", (mark,))
    conn.commit()
    deleted = cursor.rowcount > 0
    conn.close()
    return deleted


def update_monitor_mark(mark: str, outcome: str) -> None:
    conn = _connect_db()
    conn.execute("UPDATE exchange_monitor_marks SET outcome = ? WHERE mark = ?", (outcome, mark))
    conn.commit()
    conn.close()


def upsert_monitor_mark(mark: str, detail: str | None = None, outcome: str | None = None) -> None:
    """Insert-or-refresh a mark — for state that legitimately changes
    (the mirror-sync mark records which ledger status was last replayed,
    #3373). Unlike ``insert_monitor_mark`` this updates ``detail``/
    ``outcome`` on conflict."""
    conn = _connect_db()
    conn.execute(
        "INSERT INTO exchange_monitor_marks (mark, detail, outcome) VALUES (?, ?, ?) "
        "ON CONFLICT(mark) DO UPDATE SET detail = excluded.detail, outcome = excluded.outcome",
        (mark, detail, outcome),
    )
    conn.commit()
    conn.close()


def monitor_marks_with_prefix(prefix: str) -> dict[str, dict[str, Any]]:
    """All marks under ``prefix`` in ONE read — per-poll passes bulk-load
    their skip-set instead of one query per history row (#3373)."""
    conn = _connect_db()
    try:
        rows = conn.execute(
            "SELECT mark, detail, outcome, created_at FROM exchange_monitor_marks WHERE mark LIKE ?",
            (prefix + "%",),
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: {"mark": r[0], "detail": r[1], "outcome": r[2], "created_at": r[3]} for r in rows}


def monitor_mark(mark: str) -> dict[str, Any] | None:
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT mark, detail, outcome, created_at FROM exchange_monitor_marks WHERE mark = ?", (mark,))
    row = cursor.fetchone()
    conn.close()
    if row is None:
        return None
    return {"mark": row[0], "detail": row[1], "outcome": row[2], "created_at": row[3]}


def upsert_escrow_scan_inbox(entries: list[tuple[str, str, int | None]]) -> int:
    """#5019: record scan-seen escrow inflows durably — (tx_hash, tx_json,
    first_seen transaction_id). INSERT OR IGNORE: the re-check window
    re-reads the same rows every poll, so only the first sighting is kept.
    Returns the number of newly inserted rows."""
    if not entries:
        return 0
    conn = _connect_db()
    try:
        cursor = conn.executemany(
            "INSERT OR IGNORE INTO escrow_scan_inbox (tx_hash, tx_json, first_seen_id) VALUES (?, ?, ?)",
            entries,
        )
        conn.commit()
        return cursor.rowcount if cursor.rowcount is not None else 0
    finally:
        conn.close()


def get_escrow_inbox_pending(lane: str, limit: int = 500) -> list[dict[str, Any]]:
    """#5019: unhandled inbox rows for one lane ('sell'/'exchange'),
    oldest-first. A row leaves the pending set only when the lane marks
    its own done flag — the scan cursor's position is irrelevant.

    #5149: the window is the oldest-first insertion order over the rows
    DUE for retry. Insertion order is the fairness contract: every due
    row eventually reaches the front, so neither a flood of fresh rows
    nor a backlog of retries can crowd the other out — crowds-out is
    what backoff removes, not ordering. The first three attempts stay
    due immediately — a genuinely transient refusal (a recovering
    endpoint) must retry at poll cadence. Persistence is what backs
    off: from the fourth attempt the delay grows quadratically
    ((attempts−3)² × 15s, capped at one hour), so a never-handleable
    row leaves the due set instead of occupying a window slot forever —
    the pre-fix permanent-starvation defect. Rows are never dropped:
    the backoff caps, it never expires — a lock that becomes
    handleable again is always retried eventually.
    """
    import json as _json

    # Fully static per-lane SQL — interpolating even a dict-keyed column
    # literal is a bandit B608 medium, and a dead nosec is a push-hook
    # failure; two spelled-out statements are the honest shape.
    sql = {
        "sell": "SELECT tx_hash, tx_json, first_seen_id FROM escrow_scan_inbox WHERE sell_done = 0 AND (sell_last_attempt IS NULL OR strftime('%s','now') - strftime('%s', sell_last_attempt) >= MIN(MAX(sell_attempts - 3, 0) * MAX(sell_attempts - 3, 0) * 15, 3600)) ORDER BY first_seen_id ASC, tx_hash ASC LIMIT ?",
        "exchange": "SELECT tx_hash, tx_json, first_seen_id FROM escrow_scan_inbox WHERE exchange_done = 0 AND (exchange_last_attempt IS NULL OR strftime('%s','now') - strftime('%s', exchange_last_attempt) >= MIN(MAX(exchange_attempts - 3, 0) * MAX(exchange_attempts - 3, 0) * 15, 3600)) ORDER BY first_seen_id ASC, tx_hash ASC LIMIT ?",
    }[lane]
    conn = _connect_db()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, (limit,)).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            tx = _json.loads(row["tx_json"])
        except (ValueError, TypeError):
            continue
        out.append(tx)
    return out


def record_escrow_inbox_attempt(lane: str, tx_hash: str) -> None:
    """#5149: count one handling attempt for the lane's backoff clock.
    Recorded BEFORE the handler runs — a crash mid-handling must still
    advance the backoff, or a crash-poison row would hot-loop every poll.
    """
    sql = {
        "sell": "UPDATE escrow_scan_inbox SET sell_attempts = sell_attempts + 1, sell_last_attempt = datetime('now') WHERE tx_hash = ?",
        "exchange": "UPDATE escrow_scan_inbox SET exchange_attempts = exchange_attempts + 1, exchange_last_attempt = datetime('now') WHERE tx_hash = ?",
    }[lane]
    conn = _connect_db()
    try:
        conn.execute(sql, (tx_hash,))
        conn.commit()
    finally:
        conn.close()


def escrow_inbox_backlog(lane: str) -> tuple[int, float | None]:
    """#5149: (undone row count, oldest undone age in seconds) for one lane —
    the backlog-alert input. Rows in backoff count: they are still owed
    handling, just not due this poll. The age is computed in SQL because
    created_at is sqlite CURRENT_TIMESTAMP (UTC) while ``parse_stored``
    reads naive stamps as host-local — a python-side subtraction mis-ages
    every row by the host's UTC offset.
    """
    sql = {
        "sell": "SELECT COUNT(*), strftime('%s','now') - strftime('%s', MIN(created_at)) FROM escrow_scan_inbox WHERE sell_done = 0",
        "exchange": "SELECT COUNT(*), strftime('%s','now') - strftime('%s', MIN(created_at)) FROM escrow_scan_inbox WHERE exchange_done = 0",
    }[lane]
    conn = _connect_db()
    try:
        row = conn.execute(sql).fetchone()
    finally:
        conn.close()
    age = float(row[1]) if row[1] is not None else None
    return (int(row[0] or 0), age)


def mark_escrow_inbox_done(lane: str, tx_hash: str) -> None:
    """#5019: one lane is finished with an inbox row — its classification
    reached a terminal or recorded state. Retries stop here."""
    sql = {
        "sell": "UPDATE escrow_scan_inbox SET sell_done = 1 WHERE tx_hash = ?",
        "exchange": "UPDATE escrow_scan_inbox SET exchange_done = 1 WHERE tx_hash = ?",
    }[lane]
    conn = _connect_db()
    try:
        conn.execute(sql, (tx_hash,))
        conn.commit()
    finally:
        conn.close()
