"""ETH-10 escrowed AIT->ETH sell flow — quote and lock tables.

Split out of ``bridge_db.py`` (pure code motion): ``bridge_sell_quotes`` and
``bridge_sell_locks`` CRUD, status vocabularies and the float reserve /
committed-since sums. Connection handling, ``DB_PATH`` and the schema live in
``bridge_db`` — helpers are imported back from that module so a monkeypatched
``bridge_db.DB_PATH`` keeps applying here.
"""

import json
from collections.abc import Collection
from decimal import Decimal
from typing import Any

from wallet_app.utc_time import parse_stored, utc_now, utc_now_iso

from .bridge_db import _connect_db, _money_str


# ---------------------------------------------------------------------------
# ETH-10 escrowed sell flow — quote and lock tables
# ---------------------------------------------------------------------------

_SELL_QUOTE_KEYS = [
    "id",
    "shop_ait_address",
    "shop_eth_address",
    "ait_amount",
    "rate_eth_usd",
    "ait_usd",
    "fee_ait",
    "eth_amount",
    "feed_age_seconds",
    "status",
    "expires_at",
    "created_at",
]

_SELL_LOCK_KEYS = [
    "id",
    "quote_id",
    "ait_tx_hash",
    "shop_ait_address",
    "shop_eth_address",
    "amount_ait",
    "eth_amount",
    "requoted",
    "status",
    "eth_tx_hash",
    "release_nonce",
    "settle_tx_hash",
    "refund_tx_hash",
    "escrow_out_nonce",
    "escrow_out_tx",
    "locked_height",
    "locked_at",
    "error",
    "created_at",
    "released_at",
    "settled_at",
    "refunded_at",
    "resolved_by",
    "resolved_at",
    "operator_note",
    "lock_block_hash",
    "sweep_rebroadcasts",
    "sweep_last_height",
    "first_release_scan",
    "first_release_scan_at",
]

# Lock statuses whose ETH release is still possible — they reserve float.
# `failed`, `refunded` and `settled` are terminal and never counted; `released`
# already sent its ETH so it reserves nothing further. `orphaned` rows are
# refund-bound and never send ETH. `needs_review_sweep` is excluded on the
# same grounds: it is only reached after the ETH leg is already decided.
_SELL_RESERVE_STATUSES = ("locked", "releasing", "needs_review", "queued_reserve", "stale_price")

# Statuses that prove the ETH release never left the wallet — the refund
# spine is only entered on positive not_sent proof (or on pre-release
# paths that never recorded a hash, already excluded by the eth_tx_hash
# predicate). Every other status with a recorded release hash counts:
# 'releasing'/'released'/'settling'/'settled'/'queued_fee_settle' may have
# paid, 'needs_review'/'written_off'/'reorged' are ambiguous and count
# conservatively (AUDIT-WALLET-SELL-DAILY-CAP-ACCOUNTING-DRIFT-1).
_SELL_ETH_PROVEN_ABSENT_STATUSES = frozenset({"refund_pending", "refunding", "refunded", "queued_fee_refund", "failed"})

# Statuses whose lane the status alone cannot name — the persisted sweep
# intent blob decides (mirrors sell_admin._sweep_lane).
_SELL_ETH_AMBIGUOUS_STATUSES = frozenset({"needs_review_sweep", "reorged"})


def _sell_sweep_blob_is_refund(escrow_out_tx: Any, shop_ait_address: Any) -> bool:
    """True only when the stored sweep intent is definitively a REFUND —
    payload.reason 'sell_settle' means settle; any other recorded reason
    means refund; with no reason, the recipient matching the shop's AIT
    address means refund. Missing/unparseable blobs and treasury-bound
    intents return False (counted — the conservative direction)."""
    if not escrow_out_tx:
        return False
    try:
        tx = json.loads(str(escrow_out_tx))
    except (RecursionError, ValueError):
        return False
    if not isinstance(tx, dict):
        return False
    payload = tx.get("payload")
    reason = payload.get("reason") if isinstance(payload, dict) else None
    if reason == "sell_settle":
        return False
    if reason:
        return True
    to = str(tx.get("to") or "").lower()
    shop = str(shop_ait_address or "").lower()
    return bool(to and shop and to == shop)


# Every non-terminal lock status — the poll loop's worklist.
# `refund_pending` = release provably unsent, refund owed but not yet in
# flight; `queued_fee_*` = sweep parked on escrow fee-float deficit.
# `needs_review_sweep` stays on the worklist (still an open, unresolved lock)
# but the router never auto-processes it — operator action only.
_SELL_OPEN_STATUSES = (
    "locked",
    "releasing",
    "released",
    "settling",
    "refunding",
    "refund_pending",
    "stale_price",
    "queued_reserve",
    "queued_fee_settle",
    "queued_fee_refund",
    "needs_review",
    "needs_review_sweep",
    "orphaned",
)

# #3359: the sell-lock status vocabulary as data, not call-site literals.
# Terminal rows leave every worklist — a typo'd status would silently drop
# a lock from the poll AND every reserve/cap sum. update_sell_lock_status
# and insert_sell_lock validate against this set.
_SELL_TERMINAL_STATUSES = frozenset({"settled", "refunded", "reorged", "written_off", "below_fee", "failed"})
_SELL_LOCK_STATUSES = frozenset(_SELL_OPEN_STATUSES) | _SELL_TERMINAL_STATUSES


def _insert_sell_quote_row(
    cursor: Any,
    quote_id: str,
    shop_ait_address: str,
    shop_eth_address: str,
    ait_amount: Decimal,
    rate_eth_usd: Decimal,
    ait_usd: Decimal,
    fee_ait: Decimal,
    eth_amount: Decimal,
    expires_at: str,
    feed_age_seconds: Decimal | None,
) -> None:
    cursor.execute(
        """
        INSERT INTO bridge_sell_quotes (
            id, shop_ait_address, shop_eth_address, ait_amount, rate_eth_usd,
            ait_usd, fee_ait, eth_amount, feed_age_seconds, status, expires_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'quoted', ?, ?)
        """,
        (
            quote_id,
            shop_ait_address,
            shop_eth_address,
            ait_amount,
            str(rate_eth_usd),
            str(ait_usd),
            fee_ait,
            _money_str(eth_amount),
            feed_age_seconds,
            expires_at,
            utc_now_iso(),
        ),
    )


def insert_sell_quote(
    shop_ait_address: str,
    shop_eth_address: str,
    ait_amount: Decimal,
    rate_eth_usd: Decimal,
    ait_usd: Decimal,
    fee_ait: Decimal,
    eth_amount: Decimal,
    expires_at: str,
    feed_age_seconds: Decimal | None = None,
) -> str:
    """Record a new sell quote and return its id."""
    import uuid

    quote_id = f"sellq_{uuid.uuid4().hex[:12]}"
    conn = _connect_db()
    cursor = conn.cursor()
    _insert_sell_quote_row(
        cursor,
        quote_id,
        shop_ait_address,
        shop_eth_address,
        ait_amount,
        rate_eth_usd,
        ait_usd,
        fee_ait,
        eth_amount,
        expires_at,
        feed_age_seconds,
    )
    conn.commit()
    conn.close()
    return quote_id


def insert_sell_quote_capped(
    shop_ait_address: str,
    shop_eth_address: str,
    ait_amount: Decimal,
    rate_eth_usd: Decimal,
    ait_usd: Decimal,
    fee_ait: Decimal,
    eth_amount: Decimal,
    expires_at: str,
    feed_age_seconds: Decimal | None,
    *,
    max_open: int,
    min_interval_seconds: int,
) -> tuple[str | None, str | None]:
    """Atomically enforce the per-shop quote limits and insert (#3348).

    The cap count, the min-interval read and the INSERT run inside one
    ``BEGIN IMMEDIATE`` transaction — the old check-then-insert let a
    concurrent burst overshoot ``SELL_MAX_OPEN_QUOTES_PER_SHOP``. Only
    live ``'quoted'`` rows hold a slot: ``'expired'`` quotes still admit
    late locks (re-quoted at the live rate) but no longer count against
    the cap forever — nothing ever leaves 'expired'.

    Returns ``(quote_id, None)`` on success or ``(None, reason)`` with
    reason ``"open_cap"`` or ``"interval"``.
    """
    import uuid

    quote_id = f"sellq_{uuid.uuid4().hex[:12]}"
    conn = _connect_db()
    conn.isolation_level = None  # explicit transaction control below
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM bridge_sell_quotes WHERE LOWER(shop_ait_address) = LOWER(?) AND status = 'quoted'",
            (shop_ait_address,),
        )
        if int(cursor.fetchone()[0]) >= max_open:
            conn.execute("ROLLBACK")
            return None, "open_cap"
        cursor.execute(
            "SELECT created_at FROM bridge_sell_quotes WHERE LOWER(shop_ait_address) = LOWER(?) ORDER BY created_at DESC LIMIT 1",
            (shop_ait_address,),
        )
        latest_row = cursor.fetchone()
        if latest_row and latest_row[0]:
            try:
                waited = (utc_now() - parse_stored(latest_row[0])).total_seconds()
            except (TypeError, ValueError):
                waited = min_interval_seconds
            if waited < min_interval_seconds:
                conn.execute("ROLLBACK")
                return None, "interval"
        _insert_sell_quote_row(
            cursor,
            quote_id,
            shop_ait_address,
            shop_eth_address,
            ait_amount,
            rate_eth_usd,
            ait_usd,
            fee_ait,
            eth_amount,
            expires_at,
            feed_age_seconds,
        )
        conn.execute("COMMIT")
        return quote_id, None
    finally:
        conn.close()


def get_sell_quote(quote_id: str) -> dict[str, Any] | None:
    """Get a sell quote by id."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_QUOTE_KEYS is a module constant; every value is bound via ?
        "SELECT " + ", ".join(_SELL_QUOTE_KEYS) + " FROM bridge_sell_quotes WHERE id = ?",  # nosec
        (quote_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_QUOTE_KEYS, row, strict=False))


def get_all_sell_quotes(limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get all sell quotes, newest first."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_QUOTE_KEYS is a module constant; every value is bound via ?
        "SELECT " + ", ".join(_SELL_QUOTE_KEYS) + " FROM bridge_sell_quotes ORDER BY created_at DESC LIMIT ? OFFSET ?",  # nosec
        (limit, offset),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_SELL_QUOTE_KEYS, row, strict=False)) for row in rows]


def count_open_sell_quotes(shop_ait_address: str) -> int:
    """Live 'quoted' quotes a shop holds — the per-shop cap input (#3348).

    'expired' quotes no longer count: they still admit a late lock (the
    settlement lane re-quotes at the live rate) but they hold no slot —
    nothing ever transitions *out* of 'expired', so counting them let a
    handful of quotes lock a shop out of quoting permanently.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM bridge_sell_quotes WHERE LOWER(shop_ait_address) = LOWER(?) AND status = 'quoted'",
        (shop_ait_address,),
    )
    count = int(cursor.fetchone()[0])
    conn.close()
    return count


def get_latest_sell_quote_by_shop(shop_ait_address: str) -> dict[str, Any] | None:
    """Newest quote a shop requested — the per-shop rate-limit input."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_QUOTE_KEYS is a module constant; every value is bound via ?
        "SELECT "  # nosec
        + ", ".join(_SELL_QUOTE_KEYS)
        + " FROM bridge_sell_quotes WHERE LOWER(shop_ait_address) = LOWER(?) ORDER BY created_at DESC LIMIT 1",
        (shop_ait_address,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_QUOTE_KEYS, row, strict=False))


def update_sell_quote_status(quote_id: str, status: str) -> bool:
    """Update a sell quote's status."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE bridge_sell_quotes SET status = ? WHERE id = ?", (status, quote_id))
    conn.commit()
    rows_affected = cursor.rowcount
    conn.close()
    return rows_affected > 0


def purge_old_sell_quotes(cutoff_iso: str) -> int:
    """Delete dead sell quotes older than ``cutoff_iso`` — #3363: the table
    was never purged, so every per-shop quote request and poll full-scanned
    an ever-growing history.

    Only statuses that can no longer start anything are eligible:
    'expired' and 'locked' (a bound quote is pure history once its lock is
    done). 'quoted' rows stay — the poll's expiry pass owns them. A quote
    still referenced by a NON-TERMINAL lock also stays: the settlement
    path re-reads it for admission/requote, so deleting it mid-flight
    would orphan a live lock into a refund. Returns rows deleted."""
    conn = _connect_db()
    cursor = conn.cursor()
    open_placeholders = ", ".join("?" for _ in _SELL_OPEN_STATUSES)
    cursor.execute(
        f"""DELETE FROM bridge_sell_quotes
            WHERE created_at < ?
              AND status IN ('expired', 'locked')
              AND NOT EXISTS (
                SELECT 1 FROM bridge_sell_locks l
                WHERE l.quote_id = bridge_sell_quotes.id
                  AND l.status IN ({open_placeholders})
              )""",  # nosec
        (cutoff_iso, *_SELL_OPEN_STATUSES),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted


def insert_sell_lock(
    ait_tx_hash: str,
    shop_ait_address: str,
    amount_ait: Decimal,
    quote_id: str | None = None,
    shop_eth_address: str | None = None,
    eth_amount: Decimal | None = None,
    status: str = "locked",
    locked_height: int | None = None,
    lock_block_hash: str | None = None,
    error: str | None = None,
) -> str | None:
    """Record a new escrow lock. Returns the lock id, or None when the
    ait_tx_hash was already recorded (dedupe — INSERT OR IGNORE)."""
    import uuid

    if status not in _SELL_LOCK_STATUSES:
        raise ValueError(f"unknown sell lock status {status!r} — not in _SELL_LOCK_STATUSES")
    # full-hex id kept: the branch's hex[:8] truncation (32 bits) would risk
    # INSERT OR IGNORE silently dropping a legitimate lock on collision —
    # not part of the row's stated intent.
    lock_id = f"sell_{uuid.uuid4().hex}"
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO bridge_sell_locks (
            id, quote_id, ait_tx_hash, shop_ait_address, shop_eth_address,
            amount_ait, eth_amount, status, locked_height, locked_at, error, created_at,
            lock_block_hash
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lock_id,
            quote_id,
            ait_tx_hash,
            shop_ait_address,
            shop_eth_address,
            amount_ait,
            None if eth_amount is None else _money_str(eth_amount),
            status,
            locked_height,
            utc_now_iso(),
            error,
            utc_now_iso(),
            lock_block_hash,
        ),
    )
    inserted = cursor.rowcount > 0
    if not inserted:
        # INSERT OR IGNORE swallowed a conflict — find out which one.
        # ait_tx_hash already recorded = the intended dedupe -> None.
        # Anything else (the id PK) is a real collision that must not be
        # silently dropped: the lock's AIT is escrowed and unrecorded.
        cursor.execute(
            "SELECT id FROM bridge_sell_locks WHERE ait_tx_hash = ?",
            (ait_tx_hash,),
        )
        if cursor.fetchone() is None:
            conn.close()
            raise RuntimeError(f"sell lock insert conflict on id {lock_id} — no ait_tx_hash row exists")
    conn.commit()
    conn.close()
    return lock_id if inserted else None


def get_sell_lock_by_ait_tx_hash(ait_tx_hash: str) -> dict[str, Any] | None:
    """Get a sell lock by its lock transaction hash."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_LOCK_KEYS is a module constant; every value is bound via ?
        "SELECT " + ", ".join(_SELL_LOCK_KEYS) + " FROM bridge_sell_locks WHERE ait_tx_hash = ?",  # nosec
        (ait_tx_hash,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_LOCK_KEYS, row, strict=False))


def get_sell_lock_by_id(lock_id: str) -> dict[str, Any] | None:
    """Get a sell lock by its local id."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_LOCK_KEYS is a module constant; every value is bound via ?
        "SELECT " + ", ".join(_SELL_LOCK_KEYS) + " FROM bridge_sell_locks WHERE id = ?",  # nosec
        (lock_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_LOCK_KEYS, row, strict=False))


def get_sell_lock_by_quote_id(
    quote_id: str,
    exclude_ait_tx_hash: str | None = None,
    statuses: tuple[str, ...] | None = None,
    before_created_at: str | None = None,
    shop_ait_address: str | None = None,
) -> dict[str, Any] | None:
    """The lock bound to a quote, if any — a quote admits exactly one lock.
    ``statuses`` narrows which sibling rows count (terminal siblings do not
    consume the quote); ``before_created_at`` restricts to siblings recorded
    before a timestamp, so the earliest lock wins the quote.

    #3361: ``shop_ait_address`` scopes the lookup to locks paid by the
    quote's shop — quote ids are listable via /sell/list, so a stranger
    can pay into the escrow naming a live quote and mint an orphan lock
    that would otherwise win the earliest-created ordering on the public
    /sell/status/<quote_id> lookup. Non-orphaned (quote-bound) locks sort
    before orphans so a same-shop re-lock after an orphaned attempt still
    surfaces the bound row."""
    conn = _connect_db()
    cursor = conn.cursor()
    # _SELL_LOCK_KEYS is a module constant; every value is bound via ?
    query = "SELECT " + ", ".join(_SELL_LOCK_KEYS) + " FROM bridge_sell_locks WHERE quote_id = ?"  # nosec
    params: list[Any] = [quote_id]
    if exclude_ait_tx_hash:
        query += " AND ait_tx_hash != ?"
        params.append(exclude_ait_tx_hash)
    if statuses:
        query += f" AND status IN ({', '.join('?' for _ in statuses)})"
        params.extend(statuses)
    if before_created_at:
        query += " AND created_at < ?"
        params.append(before_created_at)
    if shop_ait_address:
        query += " AND LOWER(shop_ait_address) = LOWER(?)"
        params.append(shop_ait_address)
    query += " ORDER BY (status = 'orphaned'), created_at ASC LIMIT 1"
    cursor.execute(query, params)
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_LOCK_KEYS, row, strict=False))


def get_sell_lock_bound_to_quote(
    quote_id: str,
    binding_statuses: tuple[str, ...],
    exclude_ait_tx_hash: str | None = None,
    before_created_at: str | None = None,
) -> dict[str, Any] | None:
    """The lock that ever bound this quote — a quote admits exactly one
    lock, forever (#3351). A sibling counts as bound when it was admitted
    (``eth_amount`` persisted by the pricing path — terminal statuses like
    settled/refunded still consume the quote) or is still live in one of
    ``binding_statuses``. Locks that never reached admission — orphaned,
    reorged before pricing, failed pre-pricing — carry no ``eth_amount``
    and no binding status, so they do not consume the quote."""
    conn = _connect_db()
    cursor = conn.cursor()
    # _SELL_LOCK_KEYS is a module constant; every value is bound via ?
    status_placeholders = ", ".join("?" for _ in binding_statuses)
    query = "SELECT " + ", ".join(_SELL_LOCK_KEYS) + " FROM bridge_sell_locks WHERE quote_id = ?"  # nosec
    query += f" AND (eth_amount IS NOT NULL OR status IN ({status_placeholders}))"  # nosec
    params: list[Any] = [quote_id, *binding_statuses]
    if exclude_ait_tx_hash:
        query += " AND ait_tx_hash != ?"
        params.append(exclude_ait_tx_hash)
    if before_created_at:
        query += " AND created_at < ?"
        params.append(before_created_at)
    cursor.execute(query + " ORDER BY created_at ASC LIMIT 1", params)
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_SELL_LOCK_KEYS, row, strict=False))


def get_sell_quotes_by_status(statuses: tuple[str, ...]) -> list[dict[str, Any]]:
    """Get sell quotes in any of the given statuses, oldest first."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in statuses)
    cursor.execute(
        "SELECT "
        + ", ".join(_SELL_QUOTE_KEYS)
        + f" FROM bridge_sell_quotes WHERE status IN ({placeholders}) ORDER BY created_at ASC",
        statuses,
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_SELL_QUOTE_KEYS, row, strict=False)) for row in rows]


def get_sell_locks_by_status(statuses: tuple[str, ...]) -> list[dict[str, Any]]:
    """Get sell locks in any of the given statuses, oldest first."""
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in statuses)
    cursor.execute(
        "SELECT "
        + ", ".join(_SELL_LOCK_KEYS)
        + f" FROM bridge_sell_locks WHERE status IN ({placeholders}) ORDER BY created_at ASC",
        statuses,
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_SELL_LOCK_KEYS, row, strict=False)) for row in rows]


def get_open_sell_locks() -> list[dict[str, Any]]:
    """All non-terminal sell locks — the monitor's worklist."""
    return get_sell_locks_by_status(_SELL_OPEN_STATUSES)


def get_sell_inflight_sweep() -> dict[str, Any] | None:
    """The in-flight escrow sweep, if any — 'settling'/'refunding' rows hold a
    persisted intent (nonce + signed blob). Sweep serialization: a new sweep
    must not start while one is in flight."""
    rows = get_sell_locks_by_status(("settling", "refunding"))
    return rows[0] if rows else None


def get_all_sell_locks(limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get all sell locks, newest first."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        # _SELL_LOCK_KEYS is a module constant; every value is bound via ?
        "SELECT " + ", ".join(_SELL_LOCK_KEYS) + " FROM bridge_sell_locks ORDER BY created_at DESC LIMIT ? OFFSET ?",  # nosec
        (limit, offset),
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(zip(_SELL_LOCK_KEYS, row, strict=False)) for row in rows]


def update_sell_lock_status(
    ait_tx_hash: str,
    status: str,
    *,
    quote_id: str | None = None,
    shop_eth_address: str | None = None,
    eth_amount: Decimal | None = None,
    requoted: int | None = None,
    eth_tx_hash: str | None = None,
    release_nonce: int | None = None,
    settle_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    escrow_out_nonce: int | None = None,
    escrow_out_tx: str | None = None,
    resolved_by: str | None = None,
    resolved_at: str | None = None,
    operator_note: str | None = None,
    sweep_rebroadcasts: int | None = None,
    sweep_last_height: int | None = None,
    first_release_scan: str | None = None,
    error: str | None = None,
    expected_statuses: Collection[str] | None = None,
    clear_error: bool = False,
    clear_escrow_intent: bool = False,
) -> bool:
    """Update a sell lock's status and optional lifecycle fields.

    ``expected_statuses`` is the CAS predicate (#1918), same shape as
    update_deposit_status (#1796): when given, the UPDATE only lands while
    the row still sits in one of those statuses, so a stale writer cannot
    overwrite a state that has already moved on. rowcount 0 -> False.

    #3359: ``status`` is validated against ``_SELL_LOCK_STATUSES`` — an
    unknown value would drop the row from every worklist and reserve sum
    silently. Field writes stay COALESCE (None = keep), except the two
    explicit clears: ``clear_error`` NULLs ``error`` (a stale error later
    becomes the on-chain refund reason via ``_refund_pending_lock``), and
    ``clear_escrow_intent`` NULLs ``escrow_out_nonce``/``escrow_out_tx``
    (same shape as the exchange lane's clear_escrow_intent, #3365).
    """
    conn = _connect_db()
    try:
        rows_affected = _apply_sell_lock_update(
            conn,
            ait_tx_hash,
            status,
            quote_id=quote_id,
            shop_eth_address=shop_eth_address,
            eth_amount=eth_amount,
            requoted=requoted,
            eth_tx_hash=eth_tx_hash,
            release_nonce=release_nonce,
            settle_tx_hash=settle_tx_hash,
            refund_tx_hash=refund_tx_hash,
            escrow_out_nonce=escrow_out_nonce,
            escrow_out_tx=escrow_out_tx,
            resolved_by=resolved_by,
            resolved_at=resolved_at,
            operator_note=operator_note,
            sweep_rebroadcasts=sweep_rebroadcasts,
            sweep_last_height=sweep_last_height,
            first_release_scan=first_release_scan,
            error=error,
            expected_statuses=expected_statuses,
            clear_error=clear_error,
            clear_escrow_intent=clear_escrow_intent,
        )
        conn.commit()
        return rows_affected > 0
    finally:
        conn.close()


def _apply_sell_lock_update(
    conn: Any,
    ait_tx_hash: str,
    status: str,
    *,
    quote_id: str | None = None,
    shop_eth_address: str | None = None,
    eth_amount: Decimal | None = None,
    requoted: int | None = None,
    eth_tx_hash: str | None = None,
    release_nonce: int | None = None,
    settle_tx_hash: str | None = None,
    refund_tx_hash: str | None = None,
    escrow_out_nonce: int | None = None,
    escrow_out_tx: str | None = None,
    resolved_by: str | None = None,
    resolved_at: str | None = None,
    operator_note: str | None = None,
    sweep_rebroadcasts: int | None = None,
    sweep_last_height: int | None = None,
    first_release_scan: str | None = None,
    error: str | None = None,
    expected_statuses: Collection[str] | None = None,
    clear_error: bool = False,
    clear_escrow_intent: bool = False,
) -> int:
    """The UPDATE body of ``update_sell_lock_status`` on a caller-owned
    connection — no commit — so a guarded write can run the check and the
    CAS in one transaction (#5017). Returns rows affected."""
    if status not in _SELL_LOCK_STATUSES:
        raise ValueError(f"unknown sell lock status {status!r} — not in _SELL_LOCK_STATUSES")
    cursor = conn.cursor()

    timestamp_field = None
    if status in ("releasing", "released"):
        timestamp_field = "released_at"
    elif status == "settled":
        timestamp_field = "settled_at"
    elif status == "refunded":
        timestamp_field = "refunded_at"

    sets = ["status = ?"]
    params: list[Any] = [status]
    if timestamp_field:
        # timestamp_field is a hardcoded literal above, never caller input.
        # #3352: lifecycle stamps are first-write-wins — a same-status
        # rewrite ('released' after 'releasing', an operator audit stamp,
        # a re-driven lane) must not re-stamp released_at, or the 24h
        # committed-since window would restart on every touch.
        sets.append(f"{timestamp_field} = COALESCE({timestamp_field}, ?)")
        params.append(utc_now_iso())
    coalesce_fields = [
        ("quote_id", quote_id),
        ("shop_eth_address", shop_eth_address),
        ("eth_amount", None if eth_amount is None else _money_str(eth_amount)),
        ("requoted", requoted),
        ("eth_tx_hash", eth_tx_hash),
        ("release_nonce", release_nonce),
        ("settle_tx_hash", settle_tx_hash),
        ("refund_tx_hash", refund_tx_hash),
        ("resolved_by", resolved_by),
        ("resolved_at", resolved_at),
        ("operator_note", operator_note),
        ("sweep_rebroadcasts", sweep_rebroadcasts),
        ("sweep_last_height", sweep_last_height),
        ("first_release_scan", first_release_scan),
    ]
    for column, value in coalesce_fields:
        # column names are hardcoded literals above, never caller input
        sets.append(f"{column} = COALESCE(?, {column})")
        params.append(value)
    # #5243: the attestation stamp derives in the db layer — every write of
    # a scan verdict re-stamps the time, so no writer can forget it and a
    # carried-over approval always reflects when IT was written. A None
    # verdict write keeps both columns untouched.
    sets.append("first_release_scan_at = COALESCE(?, first_release_scan_at)")
    params.append(utc_now_iso() if first_release_scan is not None else None)
    if clear_escrow_intent:
        sets.append("escrow_out_nonce = NULL")
        sets.append("escrow_out_tx = NULL")
    else:
        sets.append("escrow_out_nonce = COALESCE(?, escrow_out_nonce)")
        params.append(escrow_out_nonce)
        sets.append("escrow_out_tx = COALESCE(?, escrow_out_tx)")
        params.append(escrow_out_tx)
    # #4789 (parity with the exchange lane's #3380): a clean terminal state
    # carries no error — the fee-float park reason is stale once the sweep
    # seals. An explicit ``error`` still lands (operator audit notes on
    # confirm-swept); every non-terminal status keeps COALESCE.
    if clear_error or (status in ("settled", "refunded") and error is None):
        sets.append("error = NULL")
    else:
        sets.append("error = COALESCE(?, error)")
        params.append(error)

    # every identifier in `sets` is a hardcoded literal above — column names
    # and the timestamp_field choice are never caller input; all values bound
    query = "UPDATE bridge_sell_locks SET " + ", ".join(sets) + " WHERE ait_tx_hash = ?"  # nosec
    params.append(ait_tx_hash)
    if expected_statuses:
        # The WHERE clause ends `ait_tx_hash = ?`; the CAS clause appends
        # after it. Placeholders are literal '?' per expected value.
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params.extend(expected)
    cursor.execute(query, params)
    return int(cursor.rowcount)


def update_sell_lock_status_inflight_guarded(
    ait_tx_hash: str,
    status: str,
    *,
    expected_statuses: Collection[str],
    **fields: Any,
) -> tuple[str, dict[str, Any] | None]:
    """Atomic write into an in-flight sweep status (#5017).

    Both lanes pay escrow outflows from the same account, one sweep at a
    time — the monitor serializes on the two-table union, but a check
    OUTSIDE the write races cross-process: ``sweep-now`` signs in its own
    process, so the asyncio sweep lock means nothing against the running
    service. ``BEGIN IMMEDIATE`` serializes every bridge.db writer, so the
    union check and the CAS write cannot interleave with a sweep starting
    on either lane — same discipline as the exchange lane's
    ``resolve_exchange_settlement_guarded`` (#3371).

    Returns ``("ok", None)`` on write, ``("inflight", blocker)`` when
    another sweep holds the lane (blocker carries lane/id/status),
    ``("cas_lost", None)`` when the row moved."""
    if not expected_statuses:
        raise ValueError("expected_statuses must be non-empty — an empty set would disable the CAS")
    from .bridge_db_settlement import _escrow_inflight_blocker

    conn = _connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        blocker = _escrow_inflight_blocker(conn)
        if blocker is not None:
            conn.rollback()
            return "inflight", blocker
        rows_affected = _apply_sell_lock_update(conn, ait_tx_hash, status, expected_statuses=expected_statuses, **fields)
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


def update_sell_lock_block(ait_tx_hash: str, locked_height: int, lock_block_hash: str | None) -> bool:
    """Re-anchor a lock's recorded chain position after the canonical view
    shows the inbound tx re-sealed at a different height/hash (#2889) — the
    seal-depth wait restarts on the new position."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE bridge_sell_locks SET locked_height = ?, lock_block_hash = ? WHERE ait_tx_hash = ?",
        (locked_height, lock_block_hash, ait_tx_hash),
    )
    conn.commit()
    rows_affected = cursor.rowcount
    conn.close()
    return rows_affected > 0


def get_sell_pending_eth_reserve(exclude_ait_tx_hash: str | None = None) -> Decimal:
    """ETH committed to sell locks that may still release — reserves float.

    Excludes `failed` rows: a failed lock's refund moves AIT, not ETH, so
    counting it would park float forever (#3338 aligned the withdrawal
    reserve's 'failed' handling the same way).

    ``exclude_ait_tx_hash`` (#2894) lets a release pass discount its own
    row: the row's eth_amount is already inside ``required`` for the
    payment being checked, so counting it in the reserve double-charges
    it and a max-size release can never clear the available-balance gate.

    #3363: eth_amount is a TEXT column — SQL SUM() would coerce every
    row through binary float before Decimal(str()) ever saw it. Sum in
    Python like get_exchange_pending_eth_reserve.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    placeholders = ", ".join("?" for _ in _SELL_RESERVE_STATUSES)
    sql = (
        # placeholders are literal '?' generated from _SELL_RESERVE_STATUSES; all values bound
        f"SELECT eth_amount FROM bridge_sell_locks WHERE status IN ({placeholders})"  # nosec
    )
    params: tuple = _SELL_RESERVE_STATUSES
    if exclude_ait_tx_hash is not None:
        sql += " AND ait_tx_hash != ?"
        params = (*params, exclude_ait_tx_hash)
    cursor.execute(sql, params)
    total = _sum_decimal_rows(cursor.fetchall())
    conn.close()
    return total


def get_sell_eth_tx_hashes() -> set[str]:
    """Every eth_tx_hash recorded on a sell-lock row (#5022).

    The same bridge wallet pays sell-lane releases — a scan matching only
    recipient+amount must never take a sell payout as proof for a
    withdrawal under review.
    """
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT eth_tx_hash FROM bridge_sell_locks WHERE eth_tx_hash IS NOT NULL AND eth_tx_hash != ''",  # nosec
    )
    rows = cursor.fetchall()
    conn.close()
    return {str(r[0]).lower() for r in rows if r[0]}


def get_sell_eth_committed_since(since_iso: str) -> Decimal:
    """Sum of ETH released (or possibly released) by sell locks since a
    timestamp — the persisted basis for the daily release cap.

    #3352 (AUDIT-WALLET-SELL-DAILY-CAP-ACCOUNTING-DRIFT-1):
    the count is driven by whether an ETH release LEFT, not by status
    vocabulary. ``eth_tx_hash`` is recorded in the same write as the
    'releasing' intent, so its presence means a release was signed and
    broadcast (or at minimum persisted for broadcast). A row counts unless
    its status proves the release never landed — the refund spine
    (``_SELL_ETH_PROVEN_ABSENT_STATUSES``) is only entered on positive
    not_sent proof — or, for the lane-ambiguous statuses, its stored
    sweep intent is definitively a refund. That makes a 'reorged' row
    whose ETH already left count again (the old status list dropped it),
    while refund rows that passed 'releasing' stop counting even while
    parked in 'needs_review_sweep'.

    ``written_off`` needs no special case anymore: the hash predicate
    already tells a written-off row that recorded a release (counts —
    ETH-13: operator bookkeeping does not undo a payment) from one written
    off before any release (no hash, spends nothing)."""
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT status, eth_amount, escrow_out_tx, shop_ait_address
           FROM bridge_sell_locks
           WHERE eth_tx_hash IS NOT NULL AND released_at >= ?""",
        (since_iso,),
    )
    total = Decimal(0)
    for status, amount, blob, shop_ait in cursor.fetchall():
        if status in _SELL_ETH_PROVEN_ABSENT_STATUSES:
            continue
        if status in _SELL_ETH_AMBIGUOUS_STATUSES and _sell_sweep_blob_is_refund(blob, shop_ait):
            continue
        if amount is not None:
            total += amount if isinstance(amount, Decimal) else Decimal(str(amount))
    conn.close()
    return total


def _sum_decimal_rows(rows: list[tuple[Any, ...]]) -> Decimal:
    """Sum a single-column eth_amount result set as Decimal — the TEXT
    column must never pass through SQL SUM()'s binary float (#3363)."""
    total = Decimal(0)
    for (amount,) in rows:
        if amount is not None:
            total += amount if isinstance(amount, Decimal) else Decimal(str(amount))
    return total
