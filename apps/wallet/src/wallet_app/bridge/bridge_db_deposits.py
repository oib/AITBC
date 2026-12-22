"""ETH->AIT deposit rows for the shared bridge ledger.

Split out of ``bridge_db.py`` (pure code motion): ``eth_deposits`` insert,
lookup, lifecycle-CAS and status vocabulary. Connection handling, ``DB_PATH``
and the schema live in ``bridge_db`` — helpers are imported back from that
module so a monkeypatched ``bridge_db.DB_PATH`` keeps applying here.
"""

import sqlite3
from collections.abc import Collection
from decimal import Decimal
from typing import Any

from wallet_app.utc_time import utc_now_iso

from .bridge_db import _canon_tx_hash, _connect_db, _tx_hash_keys


def get_monitor_state(key: str) -> str | None:
    """Read a ``bridge_monitor_state`` value — the shared key/value channel
    aitbc-bridge-monitor also uses (same DDL, either service may bootstrap
    the table first)."""
    conn = _connect_db()
    try:
        row = conn.execute("SELECT value FROM bridge_monitor_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_monitor_state(key: str, value: str | None) -> None:
    """Write (or clear, on None) a ``bridge_monitor_state`` value.

    #4497: write-conditional — the monitor family persists scan cursors
    every poll, and ``INSERT OR REPLACE`` rewrites the row even when the
    value is unchanged (sqlite has no write avoidance: the page is dirtied,
    the WAL grows, checkpoint churn follows — on hub this was ~30MB/10min
    of pure amplification). A change-free write is skipped entirely; the
    read cost is one cheap indexed lookup that never dirties the WAL.
    """
    conn = _connect_db()
    try:
        row = conn.execute("SELECT value FROM bridge_monitor_state WHERE key = ?", (key,)).fetchone()
        if value is None:
            if row is None:
                return  # already absent — a no-op DELETE would still cost a transaction
            conn.execute("DELETE FROM bridge_monitor_state WHERE key = ?", (key,))
        else:
            if row is not None and row[0] == value:
                return  # unchanged — no write needed
            conn.execute(
                "INSERT OR REPLACE INTO bridge_monitor_state (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()


# #3311: the embedded deposit watcher's block cursor, persisted in the
# shared bridge_monitor_state channel so a restart or outage cannot make
# the in-memory _LAST_SCANNED_BLOCK forget blocks it never scanned. The
# key is wallet-namespaced — aitbc-bridge-monitor keeps its own
# 'last_processed_block' cursor in the same table.
_DEPOSIT_SCAN_CURSOR_KEY = "wallet_deposit_last_scanned_block"


def get_deposit_scan_cursor() -> int | None:
    """Highest ETH block the deposit watcher fully scanned, or None."""
    raw = get_monitor_state(_DEPOSIT_SCAN_CURSOR_KEY)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def set_deposit_scan_cursor(block: int | None) -> None:
    """Persist (or clear, on None) the deposit watcher's scanned-block cursor.

    #4497: same write-conditional contract as ``set_monitor_state`` — the
    deposit poll calls this every cycle even when the window was empty and
    the cursor cannot advance, so an unconditional INSERT OR REPLACE here is
    the single hottest write in the wallet on a stalled or slow chain.
    """
    conn = _connect_db()
    try:
        row = conn.execute("SELECT value FROM bridge_monitor_state WHERE key = ?", (_DEPOSIT_SCAN_CURSOR_KEY,)).fetchone()
        if block is None:
            if row is None:
                return
            conn.execute("DELETE FROM bridge_monitor_state WHERE key = ?", (_DEPOSIT_SCAN_CURSOR_KEY,))
        else:
            if row is not None and row[0] == str(block):
                return
            conn.execute(
                "INSERT OR REPLACE INTO bridge_monitor_state (key, value) VALUES (?, ?)",
                (_DEPOSIT_SCAN_CURSOR_KEY, str(block)),
            )
        conn.commit()
    finally:
        conn.close()


def insert_deposit(
    tx_hash: str,
    from_address: str,
    amount_eth: Decimal,
    amount_ait: Decimal,
    recipient: str | None = None,
    deposit_address: str | None = None,
    status: str = "pending",
    error_message: str | None = None,
) -> str:
    """Insert a new deposit record. ``tx_hash`` is stored canonicalized —
    see _canon_tx_hash (issue #668).

    ``status``/``error_message`` (#3311) let the watcher ledger a deposit
    it saw but could not process (e.g. unresolvable recipient) as 'failed'
    instead of dropping it silently; the default keeps the 'pending'
    insert every existing caller relies on.
    """
    import uuid

    tx_hash = _canon_tx_hash(tx_hash)
    if status not in _ETH_DEPOSIT_STATUSES:
        raise ValueError(f"unknown deposit status: {status!r}")

    deposit_id = f"deposit_{uuid.uuid4().hex[:8]}"

    conn = _connect_db()
    cursor = conn.cursor()

    try:
        # owner='wallet' (#3040): 'pending' is this service's insert state
        # but the status alone cannot prove which deposit watcher created
        # the row — aitbc-bridge-monitor shares this table and adopts
        # pending rows it cannot prove are its own. The mark is what keeps
        # the two watchers from paying one deposit twice.
        cursor.execute(
            """
            INSERT INTO eth_deposits (id, tx_hash, from_address, recipient, amount_eth, amount_ait, status, created_at, deposit_address, owner, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'wallet', ?)
            """,
            (
                deposit_id,
                tx_hash,
                from_address,
                recipient,
                amount_eth,
                amount_ait,
                status,
                utc_now_iso(),
                deposit_address,
                error_message,
            ),
        )
        conn.commit()
        return deposit_id
    except sqlite3.IntegrityError:
        raise ValueError(f"Deposit with tx_hash {tx_hash} already exists") from None
    finally:
        conn.close()


def insert_exchange_prepay_deposit(tx_hash: str, from_address: str, amount_eth: Decimal, tag: str) -> str:
    """Record an exchange-prepay ETH deposit atomically as
    'exchange_prepay' — outside the payout loop's 'pending' vocabulary, so
    it can never be auto-minted. The raw tag the buyer typed stays in
    ``recipient``; the settlement monitor canonicalizes and validates it.
    ``amount_ait`` is 0: no AIT is owed, the credit lands exchange-side."""
    import uuid

    tx_hash = _canon_tx_hash(tx_hash)

    deposit_id = f"deposit_{uuid.uuid4().hex[:8]}"
    conn = _connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO eth_deposits (id, tx_hash, from_address, recipient, amount_eth, amount_ait, status, created_at, owner)
            VALUES (?, ?, ?, ?, ?, '0', 'exchange_prepay', ?, 'wallet')
            """,
            (
                deposit_id,
                tx_hash,
                from_address,
                f"EXCHANGE_DEPOSIT:{tag}",
                amount_eth,
                utc_now_iso(),
            ),
        )
        conn.commit()
        return deposit_id
    except sqlite3.IntegrityError:
        raise ValueError(f"Deposit with tx_hash {tx_hash} already exists") from None
    finally:
        conn.close()


def get_exchange_prepay_eth_reserve() -> Decimal:
    """ETH held for exchange-prepay deposits not yet credited
    exchange-side (#3369).

    ``eth_deposits`` rows at 'exchange_prepay'/'exchange_prepay_posting' are user ETH sitting in
    the shared float from deposit until the settlement monitor's
    ``prepaid_credit`` lands — and forever for terminal-but-unresolved
    marks (unattributable/rejected/malformed_tag). Credited deposits drop
    out of this term: ``exchange_prepaid_float_liability`` already counts
    them via exchange.db's ``prepaid_deposits`` minus committed debits,
    so counting both would double-reserve the same wei. The join keys on
    the stored ``tx_hash`` spelling — the same string the monitor marks
    ``credit:<tx_hash>`` with.
    """
    conn = _connect_db()
    try:
        rows = conn.execute(
            """
            SELECT d.amount_eth
            FROM eth_deposits d
            LEFT JOIN exchange_monitor_marks m ON m.mark = 'credit:' || d.tx_hash
            WHERE d.status IN ('exchange_prepay', 'exchange_prepay_posting')
              AND (m.mark IS NULL OR m.outcome != 'credited')
            """
        ).fetchall()
    finally:
        conn.close()
    total = Decimal(0)
    for (amount_eth,) in rows:
        total += Decimal(str(amount_eth))
    return total


def get_pending_deposits(limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
    """Get pending deposits (bounded — was an unbounded full-table scan, #1408).

    The owner predicate (#3040) keeps monitor-created 'pending' rows —
    crash remnants in the shared table — out of the wallet's pending
    vocabulary; NULL-owner legacy rows stay listed (unclaimed, operator-
    visible) exactly as before the column existed.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            WHERE status = 'pending' AND (owner IS NULL OR owner = 'wallet')
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """,
            (limit, offset),
        )

        rows = cursor.fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row[0],
            "tx_hash": row[1],
            "from_address": row[2],
            "amount_eth": row[3],
            "amount_ait": row[4],
            "status": row[5],
            "created_at": row[6],
            "verified_at": row[7],
            "completed_at": row[8],
            "recipient": row[9],
            "ait_tx_hash": row[10],
        }
        for row in rows
    ]


# Canonical eth_deposits lifecycle vocabulary (#1795 / #1424 residual):
# the mint path walks pending -> verified -> completed; 'exchange_prepay'
# rows are written by insert_exchange_prepay_deposit and consumed by the
# settlement monitor; 'rejected' is the documented operator-terminal state
# (bridge_routes /deposits filter); 'failed' is the monitor's terminal
# error state (timestamp-free write, see test_coder_c_sweep). Anything
# else is a typo that would park the row outside every worklist — reject
# it here, the only write path for this column.
#
# This table is SHARED with aitbc-bridge-monitor, whose
# BridgeDepositStatus vocabulary adds processing/pending_retry/submitted/
# written_off/funding — all rejected here at write time, and vice versa
# the monitor rejects 'verified'/'rejected' (#1919). The overlap is only
# pending/completed/failed/exchange_prepay. Consequence: a 'verified'
# (or 'pending') row the monitor did not create is invisible to every
# monitor worklist — the monitor's stranded-row detector
# (BRIDGE_STRANDED_DEPOSIT_HOURS) is the alert net, and resolution is
# deliberate (admin write-off / manual-payout / wallet-side completion),
# never an automatic monitor payout — a 'verified' row's wallet-side
# TRANSFER may already have landed.
_ETH_DEPOSIT_STATUSES = frozenset(
    {
        "pending",
        "verified",
        "minting",
        "completed",
        "exchange_prepay",
        "exchange_prepay_posting",
        "exchange_credited",
        "rejected",
        "failed",
    }
)


def update_deposit_status(deposit_id: str, status: str, *, expected_statuses: Collection[str] | None = None) -> bool:
    """Update deposit status.

    ``expected_statuses`` is the CAS predicate (#1796): when given, the
    UPDATE only lands while the row still sits in one of those statuses,
    so a stale writer cannot overwrite a state that has already moved on
    (e.g. re-verifying a completed deposit). rowcount 0 -> False.
    """
    if status not in _ETH_DEPOSIT_STATUSES:
        raise ValueError(f"unknown deposit status: {status!r}")

    # Only the status's own timestamp column is stamped: stamping
    # completed_at on a 'pending' reset fabricated a completion time that
    # _normalize_deposit then reported as processed_at (#1452). 'pending'
    # additionally clears a stale completed_at — a re-pended row was never
    # completed. timestamp_field values are hardcoded literals, never
    # caller input; `status` itself is bound as a ? parameter.
    now = utc_now_iso()
    params: tuple[str, ...]
    if status in ("verified", "minting"):
        # 'minting' stamps verified_at too: the column doubles as the mint
        # claim time for claim_deposit_mint's stale re-claim (#4407).
        query = "UPDATE eth_deposits SET status = ?, verified_at = ? WHERE id = ?"
        params = (status, now, deposit_id)
    elif status == "completed":
        query = "UPDATE eth_deposits SET status = ?, completed_at = ? WHERE id = ?"
        params = (status, now, deposit_id)
    elif status == "pending":
        query = "UPDATE eth_deposits SET status = ?, completed_at = NULL WHERE id = ?"
        params = (status, deposit_id)
    else:
        query = "UPDATE eth_deposits SET status = ? WHERE id = ?"
        params = (status, deposit_id)
    if expected_statuses:
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params = (*params, *expected)
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()

    return rows_affected > 0


def update_deposit_tx_hash(deposit_id: str, ait_tx_hash: str, *, expected_statuses: Collection[str] | None = None) -> bool:
    """Record the AIT transaction hash for a completed deposit.

    Same CAS predicate as update_deposit_status (#1796): pass
    ``{"completed"}`` so a delayed writer cannot stamp a hash onto a row
    that has since moved to another state.
    """
    query = "UPDATE eth_deposits SET ait_tx_hash = ? WHERE id = ?"
    params: tuple = (ait_tx_hash, deposit_id)
    if expected_statuses:
        expected = tuple(expected_statuses)
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        params = (*params, *expected)
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def claim_deposit_mint(deposit_id: str, *, stale_before: str | None = None) -> bool:
    """CAS the deposit's mint to one lane (#4407).

    ``verified → 'minting'`` is the single-writer gate every mint lane
    (wallet auto-mint, CLI ``mint-ait``) must win before signing: two
    lanes that both see 'verified' would both pass the dedup scan and
    double-pay. The claim also restamps ``verified_at`` — it doubles as
    the claim time.

    ``stale_before`` (ISO timestamp) additionally lets a caller re-claim a
    'minting' row whose claim has outlived it — the recovery path for a
    lane that died between claim and submit. Callers whose lane cannot
    re-derive an in-flight transfer from chain state (the auto-mint lane
    has no dedup scan) MUST pass ``None``: a stale 'minting' row may hold
    a submitted TRANSFER, and re-claiming it would mint twice.
    rowcount 0 -> False (another lane owns the mint, or the row is not
    mint-claimable).
    """
    now = utc_now_iso()
    if stale_before is None:
        query = "UPDATE eth_deposits SET status = 'minting', verified_at = ? WHERE id = ? AND status = 'verified'"
        params: tuple[str, ...] = (now, deposit_id)
    else:
        query = (
            "UPDATE eth_deposits SET status = 'minting', verified_at = ? "
            "WHERE id = ? AND (status = 'verified' "
            "OR (status = 'minting' AND (verified_at IS NULL OR verified_at < ?)))"
        )
        params = (now, deposit_id, stale_before)
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        rows_affected = cursor.rowcount
    finally:
        conn.close()
    return rows_affected > 0


def get_verified_mint_rows(limit: int = 50) -> list[dict[str, Any]]:
    """'verified'/'minting' wallet-owned rows — the auto-mint lane's
    seal-settlement worklist (#3314, extended to claimed rows by #4407).

    A row lands here after the TRANSFER submit with ``ait_tx_hash``
    recorded; rows without one are pre-#3310 legacy or a lost best-effort
    hash write — the drain resolves those on-chain by the ``deposit_id``
    payload tag instead. 'minting' rows are included: a claimed row whose
    submit already happened still owes seal settlement, and a claimed row
    still pre-submit resolves to 'pending' here (no hash, no sealed match)
    rather than being touched. ``owner IS NULL`` legacy rows stay listed,
    same convention as ``get_pending_deposits``. Oldest first: a stuck row
    must not starve newer mints out of the bounded page.
    """
    conn = _connect_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, tx_hash, amount_ait, status, created_at, recipient, ait_tx_hash
        FROM eth_deposits
        WHERE status IN ('verified', 'minting') AND (owner IS NULL OR owner = 'wallet')
        ORDER BY created_at ASC
        LIMIT ?
        """,
        (limit,),
    )

    rows = cursor.fetchall()
    conn.close()

    return [
        {
            "id": row[0],
            "tx_hash": row[1],
            "amount_ait": row[2],
            "status": row[3],
            "created_at": row[4],
            "recipient": row[5],
            "ait_tx_hash": row[6],
        }
        for row in rows
    ]


def sum_pending_mint_ait(exclude_deposit_id: str) -> Decimal:
    """AIT committed to non-terminal wallet mint rows ('pending' +
    'verified' + 'minting') — the auto-mint cap's committed term (#3314,
    mirroring the dedicated monitor's ``sum_committed_ait`` #2828;
    'minting' added by #4407 — a claimed row is paid-or-paying too).

    All three statuses are owed: 'pending' rows will be minted by this
    lane, 'verified' rows are paid-or-paying, and 'minting' rows are
    claimed mid-mint. ``exclude_deposit_id`` drops the
    row being evaluated so a retry does not double-count itself. Summed in
    Python — sqlite SUM() over the NUMERIC-text column loses Decimal
    exactness, and the worklists are small by construction.
    """
    conn = _connect_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT amount_ait FROM eth_deposits
        WHERE status IN ('pending', 'verified', 'minting')
          AND (owner IS NULL OR owner = 'wallet')
          AND id != ?
        """,
        (exclude_deposit_id,),
    )

    total = Decimal("0")
    for (amount_ait,) in cursor.fetchall():
        total += amount_ait if isinstance(amount_ait, Decimal) else Decimal(str(amount_ait))
    conn.close()
    return total


def get_deposit_by_tx_hash(tx_hash: str) -> dict[str, Any] | None:
    """Get deposit by transaction hash."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            WHERE lower(tx_hash) IN (?, ?)
        """,
            _tx_hash_keys(tx_hash),
        )

        row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        return None

    return {
        "id": row[0],
        "tx_hash": row[1],
        "from_address": row[2],
        "amount_eth": row[3],
        "amount_ait": row[4],
        "status": row[5],
        "created_at": row[6],
        "verified_at": row[7],
        "completed_at": row[8],
        "recipient": row[9],
        "ait_tx_hash": row[10],
    }


def get_deposit_by_id(deposit_id: str) -> dict[str, Any] | None:
    """Get deposit by its local deposit id."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            WHERE id = ?
        """,
            (deposit_id,),
        )

        row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        return None

    return {
        "id": row[0],
        "tx_hash": row[1],
        "from_address": row[2],
        "amount_eth": row[3],
        "amount_ait": row[4],
        "status": row[5],
        "created_at": row[6],
        "verified_at": row[7],
        "completed_at": row[8],
        "recipient": row[9],
        "ait_tx_hash": row[10],
    }


def get_all_deposits(limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get all deposits with pagination."""
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """,
            (limit, offset),
        )

        rows = cursor.fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row[0],
            "tx_hash": row[1],
            "from_address": row[2],
            "amount_eth": row[3],
            "amount_ait": row[4],
            "status": row[5],
            "created_at": row[6],
            "verified_at": row[7],
            "completed_at": row[8],
            "recipient": row[9],
            "ait_tx_hash": row[10],
        }
        for row in rows
    ]


def get_deposits_by_status(status: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get deposits filtered to one lifecycle status, newest first (#2549).

    ``status`` is bound as a parameter; callers validate it against
    ``_ETH_DEPOSIT_STATUSES`` before reaching the route layer.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            WHERE status = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """,
            (status, limit, offset),
        )

        rows = cursor.fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row[0],
            "tx_hash": row[1],
            "from_address": row[2],
            "amount_eth": row[3],
            "amount_ait": row[4],
            "status": row[5],
            "created_at": row[6],
            "verified_at": row[7],
            "completed_at": row[8],
            "recipient": row[9],
            "ait_tx_hash": row[10],
        }
        for row in rows
    ]


def get_deposits_by_recipient(recipient: str, limit: int = 10) -> list[dict[str, Any]]:
    """Get deposits for a single AIT recipient, newest first.

    Non-enumerable counterpart to get_all_deposits: the caller must already
    know the recipient address, so this can stay public where the full index
    is operator-only. Matching is case-insensitive because recipients arrive
    both checksummed and lowercase depending on how the depositor encoded
    the transaction data field.
    """
    conn = _connect_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, tx_hash, from_address, amount_eth, amount_ait, status, created_at, verified_at, completed_at, recipient, ait_tx_hash
            FROM eth_deposits
            WHERE LOWER(recipient) = LOWER(?)
            ORDER BY created_at DESC
            LIMIT ?
        """,
            (recipient, limit),
        )

        rows = cursor.fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row[0],
            "tx_hash": row[1],
            "from_address": row[2],
            "amount_eth": row[3],
            "amount_ait": row[4],
            "status": row[5],
            "created_at": row[6],
            "verified_at": row[7],
            "completed_at": row[8],
            "recipient": row[9],
            "ait_tx_hash": row[10],
        }
        for row in rows
    ]
