"""
ETH-AIT Bridge Database
SQLite database for tracking ETH deposits and AIT minting operations.
"""

import logging
import os
import sqlite3
import threading
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Static-only re-exports: gives mypy/ruff the real signatures of every
    # name the bridge_db_<domain> modules own, while runtime resolution stays
    # lazy through __getattr__ below (the submodules import _connect_db and
    # DB_PATH back from this module, so they cannot be imported eagerly —
    # see the facade comment at the bottom of this file).
    from .bridge_db_deposits import (
        _ETH_DEPOSIT_STATUSES as _ETH_DEPOSIT_STATUSES,
        get_all_deposits,
        get_deposit_by_id,
        get_deposit_by_tx_hash,
        get_deposit_scan_cursor,
        get_deposits_by_recipient,
        get_exchange_prepay_eth_reserve,
        get_pending_deposits,
        insert_deposit,
        insert_exchange_prepay_deposit,
        set_deposit_scan_cursor,
        update_deposit_status,
        update_deposit_tx_hash,
    )
    from .bridge_db_sell import (
        _SELL_ETH_PROVEN_ABSENT_STATUSES as _SELL_ETH_PROVEN_ABSENT_STATUSES,
        _SELL_LOCK_KEYS as _SELL_LOCK_KEYS,
        _SELL_LOCK_STATUSES as _SELL_LOCK_STATUSES,
        _SELL_OPEN_STATUSES as _SELL_OPEN_STATUSES,
        _SELL_TERMINAL_STATUSES as _SELL_TERMINAL_STATUSES,
        _SELL_QUOTE_KEYS as _SELL_QUOTE_KEYS,
        _SELL_RESERVE_STATUSES as _SELL_RESERVE_STATUSES,
        count_open_sell_quotes,
        get_all_sell_locks,
        get_all_sell_quotes,
        get_latest_sell_quote_by_shop,
        get_open_sell_locks,
        get_sell_eth_committed_since,
        get_sell_eth_tx_hashes,
        get_sell_inflight_sweep,
        get_sell_lock_by_ait_tx_hash,
        get_sell_lock_by_id,
        get_sell_lock_by_quote_id,
        get_sell_lock_bound_to_quote,
        get_sell_locks_by_status,
        get_sell_pending_eth_reserve,
        get_sell_quote,
        get_sell_quotes_by_status,
        insert_sell_lock,
        insert_sell_quote,
        purge_old_sell_quotes,
        update_sell_lock_status,
        update_sell_lock_status_inflight_guarded as update_sell_lock_status_inflight_guarded,
        update_sell_lock_block,
        update_sell_quote_status,
    )
    from .bridge_db_settlement import (
        _EXCHANGE_ETH_PROVEN_ABSENT_STATUSES as _EXCHANGE_ETH_PROVEN_ABSENT_STATUSES,
        _EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES as _EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES,
        _EXCHANGE_SETTLEMENT_OPEN_STATUSES as _EXCHANGE_SETTLEMENT_OPEN_STATUSES,
        _EXCHANGE_SETTLEMENT_RESERVE_STATUSES as _EXCHANGE_SETTLEMENT_RESERVE_STATUSES,
        _EXCHANGE_SETTLEMENT_STATUSES as _EXCHANGE_SETTLEMENT_STATUSES,
        _SETTLEMENT_SELECT_COLS as _SETTLEMENT_SELECT_COLS,
        _row_to_settlement as _row_to_settlement,
        exchange_trade_ids_in_eth_reserve,
        get_exchange_eth_tx_hashes,
        update_exchange_settlement_inflight_guarded as update_exchange_settlement_inflight_guarded,
        find_exchange_settlements,
        find_order_refund_by_lock_tx_hash,
        get_exchange_eth_committed_since,
        get_exchange_inflight_sweep,
        get_exchange_pending_eth_reserve,
        get_exchange_settlement,
        get_open_exchange_settlements,
        delete_monitor_mark,
        exchange_escrow_inflight_blocker,
        escrow_inbox_backlog,
        get_escrow_inbox_pending,
        mark_escrow_inbox_done,
        record_escrow_inbox_attempt,
        upsert_escrow_scan_inbox,
        insert_exchange_settlement,
        insert_monitor_mark,
        insert_order_refund_with_lock_mark,
        list_exchange_settlements,
        resolve_exchange_settlement_guarded,
        monitor_mark,
        monitor_marks_with_prefix,
        update_exchange_settlement,
        update_monitor_mark,
        upsert_monitor_mark,
    )
    from .bridge_db_withdrawals import (
        _WITHDRAWAL_ETH_COMMITTED_STATUSES as _WITHDRAWAL_ETH_COMMITTED_STATUSES,
        _WITHDRAWAL_STATUSES as _WITHDRAWAL_STATUSES,
        get_all_withdrawals,
        get_awaiting_depth_withdrawals,
        get_pending_release_withdrawals,
        get_pending_withdrawals,
        get_refund_interrupted_withdrawals,
        get_unresolved_withdrawals,
        get_other_refund_tx_hashes,
        get_other_eth_tx_hashes,
        get_release_attempts,
        get_unrefunded_failed_withdrawals,
        get_unrefunded_rejected_withdrawals,
        get_resumable_withdrawals,
        get_withdrawal_by_ait_tx_hash,
        get_withdrawal_eth_committed_since,
        get_withdraw_scan_cursor,
        insert_withdrawal,
        record_release_attempt,
        set_withdraw_scan_cursor,
        set_withdrawal_refund_intent,
        update_release_attempt,
        update_withdrawal_block,
        update_withdrawal_pricing,
        update_withdrawal_status,
    )


def default_db_path() -> str:
    """Env-derived ledger path — BRIDGE_DEPOSITS_DB, else DATA_DIR/data.

    #3337: recomputed by the admin CLIs after --env-file loads; the
    import-time DB_PATH below only sees the shell environment."""
    return (os.getenv("BRIDGE_DEPOSITS_DB") or "").strip() or os.path.join(
        os.getenv("AITBC_DATA_DIR", os.getenv("DATA_DIR", "/var/lib/aitbc")),
        "data",
        "bridge_deposits.db",
    )


DB_PATH = default_db_path()


# Preserve exact Decimal values through SQLite NUMERIC columns.  SQLite itself
# stores NUMERIC values as integer or real, but by round-tripping through
# Decimal(str(value)) on the way out we keep the textual (not binary-float)
# representation that downstream code needs for the no-float-money rule.
sqlite3.register_adapter(Decimal, lambda d: str(d))
sqlite3.register_converter("NUMERIC", lambda b: Decimal(b.decode()))
# The schema uses TIMESTAMP columns but stores ISO-8601 strings (with a "T").
# Override the deprecated default timestamp converter so it returns the raw
# string and does not split on the old "YYYY-MM-DD HH:MM:SS" format.
sqlite3.register_converter("TIMESTAMP", lambda b: b.decode())


# Keep in sync with bridge_monitor.storage.canon_tx_hash — this app shares
# the eth_deposits table with aitbc-bridge-monitor (BRIDGE_DEPOSITS_DB), so
# both writers must land the same key spelling or the UNIQUE dedupe fails
# and one ETH deposit can be paid out twice (issue #668). The RPC JSON
# hash is 0x-prefixed while web3's tx.hash.hex() is bare.
_HEX_CHARS = frozenset("0123456789abcdef")


def _canon_tx_hash(value: str) -> str:
    """Canonical ``0x``-prefixed lowercase ETH tx hash; non-hex synthetic
    ids pass through unchanged."""
    s = str(value)
    body = s[2:] if s[:2].lower() == "0x" else s
    lowered = body.lower()
    if not lowered or any(c not in _HEX_CHARS for c in lowered):
        return s
    return "0x" + lowered


def _tx_hash_keys(value: str) -> tuple[str, str]:
    """Stored spellings a tx_hash lookup must cover: canonical plus the
    legacy unprefixed form written by the other writer. Pair with
    ``lower(tx_hash)`` so mixed-case legacy rows also match."""
    canon = _canon_tx_hash(value)
    return (canon, canon[2:] if canon.startswith("0x") else canon)


def _canon_withdrawal_tx_hashes(conn: sqlite3.Connection) -> None:
    """#3341: rewrite eth_withdrawals.ait_tx_hash (and the release-attempt
    audit's copy) to the canonical 0x-lowercase spelling. Rows written
    before canonicalisation keep their raw listing spelling; without this
    pass a lookup keyed on the canonical form would miss them."""
    for table in ("eth_withdrawals", "eth_withdrawal_release_attempts"):
        # table is a hardcoded literal from the tuple above, never input
        for row_id, value in conn.execute(f"SELECT id, ait_tx_hash FROM {table}").fetchall():  # nosec B608
            canon = _canon_tx_hash(value or "")
            if canon == value:
                continue
            try:
                conn.execute(f"UPDATE {table} SET ait_tx_hash = ? WHERE id = ?", (canon, row_id))  # nosec
            except sqlite3.IntegrityError:
                # Two legacy spellings of one hash collapsing onto the same
                # canonical key — leave the row; the UNIQUE dedupe keeps it.
                logging.getLogger(__name__).warning(
                    "withdrawal hash canonicalisation skipped %s row %s (collision)", table, row_id
                )


def _money_str(value: Decimal | float | str | None) -> str:
    """Return a fixed-point, no-exponent decimal string for money amounts."""
    if value is None:
        return ""
    d = Decimal(str(value))
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


# WAL + busy_timeout parity with aitbc_chain.database._set_sqlite_pragmas.
# This DB has two writer services (wallet + bridge-monitor) and previously
# ran rollback-journal mode with sqlite3's 5s default busy wait — lock
# contention surfaced as "database is locked" far earlier than intended
# (#1559). busy_timeout is per-connection; journal_mode is persistent but
# re-asserting it on an already-WAL file is a no-op read.
class _PersistentConn(sqlite3.Connection):
    """A cached sqlite3.Connection with end-of-use close semantics (#4497).

    In WAL mode the transient open/write/close cycle is itself the write
    amplifier — closing the last connection to the database attempts a
    checkpoint, and every fresh open rebuilds wal-index (shm) state, so
    the per-poll helper calls dirtied shm pages and fed WAL/checkpoint
    write volume even when no row content changed (the validator's strace:
    80 openings/75s, 704 shm-page writes). Every helper body in this module
    family already ends in ``conn.close()``; caching one connection per
    thread per path converts those call sites without touching them.

    ``close()`` is NOT a pure no-op: it rolls back any uncommitted
    transaction remnant, reproducing exactly what real close did with
    uncommitted state in the transient world. Without this, a helper that
    raises between write and commit would leak its open transaction into
    every subsequent user of the shared connection — stale reads, writes
    piling into one never-committed transaction. Committed work is
    unaffected (it is already durable); only the error path changes back
    to the old semantics.

    ``close()`` also restores the factory-default connection state —
    ``isolation_level`` back to legacy ``""`` and ``row_factory`` back to
    ``None`` (plain tuples). In the transient world every helper opened a
    fresh connection, so a caller mutating these attributes could never
    affect anyone else; on a shared cached connection the mutation would
    otherwise be inherited by the next user. The concrete case is
    ``insert_sell_quote_capped`` setting ``isolation_level = None`` for
    explicit BEGIN/COMMIT control: without the reset, subsequent legacy
    DML on the cached connection never opens an implicit transaction, so
    there is nothing for commit/rollback semantics to govern — silent
    autocommit where the caller expects transactional behaviour (the
    validator's third-respin isolation-poisoning reproduction). Resetting
    at end-of-use keeps every checkout indistinguishable from a fresh
    open, which is exactly the transient-world invariant.

    Descriptor lifetime is bounded by the LRU cache below: eviction calls
    the REAL close (base-class method), so throwaway-path test suites and
    any path diversity cannot accumulate fds without limit — the validator's
    Errno-24 reproduction on the first respin.
    """

    def close(self) -> None:
        if self.in_transaction:
            self.rollback()
        # "" is the genuine fresh-connection default in python 3.13 (verified:
        # sqlite3.connect(':memory:').isolation_level == '') — typeshed types
        # the attribute narrower than the runtime reality.
        self.isolation_level = ""  # type: ignore[assignment]
        self.row_factory = None

    def _really_close(self) -> None:
        """The genuine close — eviction/thread-teardown path only."""
        sqlite3.Connection.close(self)


_LRU_CAPACITY = 16


# Thread-local LRU cache: asyncio monitor loops share one connection per
# thread per database path, and FastAPI's sync-endpoint threadpool threads
# each get their own (bounded by the pool). check_same_thread stays
# satisfied because no connection ever crosses threads. WAL readers/writers
# coexist across processes, so holding connections open does not lock out
# the bridge-monitor service — and intra-process interleaving is impossible
# for the synchronous helpers (no await can land mid-call). The capacity
# bound with real close on eviction keeps descriptor lifetime bounded:
# production threads touch one or two paths forever-hot, while test suites
# cycling hundreds of throwaway paths evict and really close (#4497
# validator Errno-24).
_thread_local = threading.local()


def _connect_db(path: str | None = None) -> _PersistentConn:
    """Open the thread's persistent bridge DB connection (Decimal-enabled).

    #4497: one long-lived connection per thread per path — see
    _PersistentConn for why the transient cycle was the amplifier.
    """
    from collections import OrderedDict

    key = path or DB_PATH
    cache: OrderedDict[str, _PersistentConn] = getattr(_thread_local, "bridge_conns", None) or OrderedDict()
    if not cache:
        _thread_local.bridge_conns = cache
    cached = cache.get(key)
    if cached is not None:
        cache.move_to_end(key)
        return cached
    conn = sqlite3.connect(
        key,
        detect_types=sqlite3.PARSE_DECLTYPES,
        timeout=30,
        factory=_PersistentConn,
    )
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    cache[key] = conn
    while len(cache) > _LRU_CAPACITY:
        _evicted_path, evicted = cache.popitem(last=False)
        try:
            evicted._really_close()
        except sqlite3.Error:  # eviction must never break the caller's connect
            logging.getLogger(__name__).warning("evicted bridge db connection failed to close", exc_info=True)
    return conn


# ---------------------------------------------------------------------------
# Cross-process ETH-release flock (WITHDRAW-RETRY-LOCK-1 / #1921)
# ---------------------------------------------------------------------------
#
# Every ETH-release lane — the withdraw monitor's _release_eth_for_withdrawal,
# the sell-escrow and exchange-settlement release sections, and the
# withdraw_admin release-retry CLI — signs from ETH_WALLET_ADDRESS: ONE nonce
# space shared by every process that can release. ETH_RELEASE_NONCE_LOCK is
# asyncio-only and cannot serialize the CLI against the wallet service, so
# the nonce→sign→record→broadcast section is additionally guarded by this
# flock. The path derives from DB_PATH at call time so BRIDGE_DEPOSITS_DB /
# DATA_DIR overrides (and test monkeypatching) relocate it with the ledger —
# the same convention as the bridge-monitor admin flock on <db>.admin.lock.
#
# _RELEASE_LOCK_STATE is this process's hold registry: lock path ->
# [fd, depth]. It makes the lock re-entrant: withdraw_admin holds it around
# the whole retry command while _release_eth_for_withdrawal takes it again
# inside — without the registry the second flock on a fresh fd would
# self-deadlock.

_RELEASE_LOCK_STATE: dict[str, list[int]] = {}


def _eth_release_lock_path() -> str:
    return f"{DB_PATH}.eth_release.lock"


def _eth_release_lock_reacquire() -> int | None:
    """Depth-counted re-acquire when this process already holds the flock."""
    state = _RELEASE_LOCK_STATE.get(_eth_release_lock_path())
    if state is None:
        return None
    state[1] += 1
    return state[0]


def try_eth_release_lock() -> int | None:
    """Take the ETH-release flock without blocking.

    Returns the lock fd (release via :func:`release_eth_release_lock`) or
    None when another process holds it — or the lock file cannot be opened
    (EACCES on a foreign-owned file, #3337) — monitor lanes poll this
    inside an asyncio sleep loop, one-shot admin commands refuse outright
    (the bridge-monitor ``try_admin_lock`` convention). Re-entrant within
    this process via the hold registry.
    """
    held = _eth_release_lock_reacquire()
    if held is not None:
        return held
    import fcntl

    path = _eth_release_lock_path()
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        # #3337: EACCES on a foreign-owned lock file (e.g. root-created by
        # an admin run) is a pre-intent retry, same as a busy lock — the
        # caller's poll/refuse path owns the wait, nothing was signed.
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    if os.geteuid() == 0:
        # #3337: a root-held acquire may have just created the file
        # root-owned 0o600 — hand it to the ledger's owner so the service
        # user can open it. Also heals a stale root-owned file.
        try:
            st = os.stat(DB_PATH)
            os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass
    _RELEASE_LOCK_STATE[path] = [fd, 1]
    # #3340: record the holder pid so a waiter can name a suspended or hung
    # holder instead of staring at an anonymous flock. Advisory only — the
    # flock itself is the truth; the pid goes stale harmlessly on release.
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass
    return fd


def eth_release_lock_holder_pid() -> int | None:
    """Pid recorded in the ETH-release lock file by its current holder, or
    None when unreadable/absent (#3340). Advisory — callers must not treat
    it as proof of anything beyond 'someone wrote this while holding'."""
    try:
        with open(_eth_release_lock_path(), encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def release_eth_release_lock(fd: int) -> None:
    """Drop one hold on the ETH-release flock; unlocks and closes at depth 0."""
    import fcntl

    for path, state in list(_RELEASE_LOCK_STATE.items()):
        if state[0] != fd:
            continue
        state[1] -= 1
        if state[1] > 0:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
            del _RELEASE_LOCK_STATE[path]
        return


def _add_column_if_not_exists(conn, table, column, col_type):
    """Add a column to a table if it does not already exist."""
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(" + table + ")")
    columns = {row[1] for row in cursor.fetchall()}
    if column in columns:
        return
    try:
        cursor.execute("ALTER TABLE " + table + " ADD COLUMN " + column + " " + col_type)
    except sqlite3.OperationalError:
        # aitbc-bridge-monitor runs the same ALTERs on the shared table —
        # its init_db can win the race between our PRAGMA check and this
        # ALTER (#3322). Re-check before forgiving; a still-missing column
        # (e.g. a locked DB) re-raises. Mirrors bridge-monitor storage.py.
        cursor.execute("PRAGMA table_info(" + table + ")")
        if column not in {row[1] for row in cursor.fetchall()}:
            raise


def init_db() -> None:
    """Initialize the bridge database with required tables."""
    canonical_dir = os.path.realpath(
        os.path.join(os.getenv("AITBC_DATA_DIR", os.getenv("DATA_DIR", "/var/lib/aitbc")), "data")
    )
    if not os.path.realpath(DB_PATH).startswith(canonical_dir + os.sep):
        logging.getLogger(__name__).warning(
            "bridge ledger path %s is outside %s — expected under DATA_DIR/data; check BRIDGE_DEPOSITS_DB",
            DB_PATH,
            canonical_dir,
        )
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = _connect_db()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS eth_deposits (
            id TEXT PRIMARY KEY,
            tx_hash TEXT UNIQUE NOT NULL,
            from_address TEXT NOT NULL,
            recipient TEXT,
            amount_eth NUMERIC NOT NULL,
            amount_ait NUMERIC NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            ait_tx_hash TEXT,
            eth_usd_price TEXT,
            ait_usd_price TEXT,
            error_message TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            verified_at TIMESTAMP,
            completed_at TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            eth_usd_price NUMERIC NOT NULL,
            eth_eur_price NUMERIC NOT NULL,
            exchange_rate_usd NUMERIC NOT NULL,
            exchange_rate_eur NUMERIC NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS eth_withdrawals (
            id TEXT PRIMARY KEY,
            ait_tx_hash TEXT UNIQUE NOT NULL,
            from_address TEXT NOT NULL,
            eth_address TEXT NOT NULL,
            amount_ait NUMERIC NOT NULL,
            fee_ait NUMERIC NOT NULL,
            net_ait NUMERIC NOT NULL,
            amount_eth NUMERIC NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            eth_tx_hash TEXT,
            refund_tx_hash TEXT,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            released_at TIMESTAMP,
            completed_at TIMESTAMP,
            refunded_at TIMESTAMP
        )
    """)

    # Migrate existing tables from REAL to NUMERIC column affinity.
    # SQLite doesn't support ALTER COLUMN TYPE, so we recreate the table
    # (standard SQLite migration pattern). Only runs if columns are REAL.
    _migrate_real_to_numeric(conn)
    _add_column_if_not_exists(conn, "eth_deposits", "recipient", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "ait_tx_hash", "TEXT")
    # Lifecycle columns the standalone aitbc-bridge-monitor writes — the
    # monitor and the wallet share eth_deposits as the single deposit table.
    _add_column_if_not_exists(conn, "eth_deposits", "eth_usd_price", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "ait_usd_price", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "error_message", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "retry_count", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_not_exists(conn, "eth_deposits", "next_retry_at", "TEXT")
    # SUBMITTED-era lifecycle columns (standalone monitor writes these;
    # keep the shared table's shape identical from either side).
    _add_column_if_not_exists(conn, "eth_deposits", "signed_tx", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "envelope_hash", "TEXT")
    _add_column_if_not_exists(conn, "eth_deposits", "submitted_height", "INTEGER")
    _add_column_if_not_exists(conn, "eth_deposits", "rebroadcast_count", "INTEGER NOT NULL DEFAULT 0")
    # B13: which bridge wallet actually received the deposit. NULL on rows
    # that predate the column — the reconcile reports them "address unknown"
    # and treats them as the configured current wallet. No backfill.
    _add_column_if_not_exists(conn, "eth_deposits", "deposit_address", "TEXT")
    # #3040: row ownership — 'wallet' on rows this service inserts,
    # 'monitor' on aitbc-bridge-monitor rows, NULL on pre-column rows
    # (ambiguous). The monitor adopts 'pending' rows into its payout
    # pipeline only when owner='monitor', so this mark is what keeps the
    # two deposit watchers from paying the same deposit twice. The
    # monitor's init_db runs the same ALTER — whichever starts first
    # migrates the shared table forward.
    _add_column_if_not_exists(conn, "eth_deposits", "owner", "TEXT")
    # ETH-9: nonce recorded before an ETH release is broadcast, so a crash or
    # restart can prove from the chain whether the send consumed the nonce.
    _add_column_if_not_exists(conn, "eth_withdrawals", "release_nonce", "INTEGER")
    # ETH-14: operator release-retry bookkeeping. retry_count on the row is
    # bumped per attempt; every attempt is recorded in
    # eth_withdrawal_release_attempts with operator + note + outcome.
    _add_column_if_not_exists(conn, "eth_withdrawals", "retry_count", "INTEGER NOT NULL DEFAULT 0")
    # F3: the AIT-side block the withdraw sealed in, recorded when the row is
    # created so the monitor can demand BRIDGE_WITHDRAW_SEAL_DEPTH before
    # paying and detect a reorg that moved the tx to a different block.
    _add_column_if_not_exists(conn, "eth_withdrawals", "ait_block_height", "INTEGER")
    _add_column_if_not_exists(conn, "eth_withdrawals", "ait_block_hash", "TEXT")
    # #5011: the full signed refund envelope (JSON) beside its hash — a stop
    # after the refund POST is finished by re-sending the identical bytes,
    # never by signing a second envelope (same pattern as the sell lane's
    # escrow_out_tx).
    _add_column_if_not_exists(conn, "eth_withdrawals", "refund_envelope", "TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS eth_withdrawal_release_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ait_tx_hash TEXT NOT NULL,
            eth_tx_hash TEXT,
            release_nonce INTEGER,
            resolved_by TEXT,
            resolved_at TIMESTAMP,
            operator_note TEXT,
            outcome TEXT NOT NULL DEFAULT 'attempted'
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_withdrawal_release_attempts_tx ON eth_withdrawal_release_attempts(ait_tx_hash)"
    )

    # ETH-10: escrowed AIT->ETH sell flow. Quotes are hub-issued price
    # promises; locks are the shop-signed TRANSFERs to AIT_SELL_ESCROW.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bridge_sell_quotes (
            id TEXT PRIMARY KEY,
            shop_ait_address TEXT NOT NULL,
            shop_eth_address TEXT NOT NULL,
            ait_amount NUMERIC NOT NULL,
            rate_eth_usd TEXT NOT NULL,
            ait_usd TEXT NOT NULL,
            fee_ait NUMERIC NOT NULL,
            eth_amount TEXT NOT NULL,
            feed_age_seconds NUMERIC,
            status TEXT NOT NULL DEFAULT 'quoted',
            expires_at TIMESTAMP NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bridge_sell_locks (
            id TEXT PRIMARY KEY,
            quote_id TEXT,
            ait_tx_hash TEXT UNIQUE NOT NULL,
            shop_ait_address TEXT NOT NULL,
            shop_eth_address TEXT,
            amount_ait NUMERIC NOT NULL,
            eth_amount TEXT,
            requoted INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'locked',
            eth_tx_hash TEXT,
            release_nonce INTEGER,
            settle_tx_hash TEXT,
            refund_tx_hash TEXT,
            escrow_out_nonce INTEGER,
            escrow_out_tx TEXT,
            sweep_rebroadcasts INTEGER NOT NULL DEFAULT 0,
            sweep_last_height INTEGER,
            locked_height INTEGER,
            locked_at TIMESTAMP,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            released_at TIMESTAMP,
            settled_at TIMESTAMP,
            refunded_at TIMESTAMP,
            resolved_by TEXT,
            resolved_at TIMESTAMP,
            operator_note TEXT,
            lock_block_hash TEXT
        )
    """)

    # Sell tables are new in ETH-10; these ALTERs keep any early dev DB whole.
    _add_column_if_not_exists(conn, "bridge_sell_locks", "escrow_out_nonce", "INTEGER")
    _add_column_if_not_exists(conn, "bridge_sell_locks", "escrow_out_tx", "TEXT")
    # #3043: re-broadcast budget for the current sweep intent — an
    # unlandable blob escalates to needs_review_sweep instead of looping.
    _add_column_if_not_exists(conn, "bridge_sell_locks", "sweep_rebroadcasts", "INTEGER NOT NULL DEFAULT 0")
    # #3355: chain-height high-water mark for the re-broadcast budget — the
    # count advances only when the head moves, so a stalled chain cannot
    # exhaust it.
    _add_column_if_not_exists(conn, "bridge_sell_locks", "sweep_last_height", "INTEGER")
    # #2889: canonical-recheck anchor — the block hash the lock tx sealed in,
    # so a same-height reorg is detectable, not just a height change.
    _add_column_if_not_exists(conn, "bridge_sell_locks", "lock_block_hash", "TEXT")
    # ETH-13: operator-resolution audit columns (sell_admin writes them on
    # every resolution — confirm-swept/requeue/write-off/sweep-now).
    _add_column_if_not_exists(conn, "bridge_sell_locks", "resolved_by", "TEXT")
    _add_column_if_not_exists(conn, "bridge_sell_locks", "resolved_at", "TIMESTAMP")
    _add_column_if_not_exists(conn, "bridge_sell_locks", "operator_note", "TEXT")
    # #5198: machine-readable first-release scan evidence — 'match'/'cap_hit'/
    # 'no_horizon' when the restore scan parks the row, 'operator_cleared'
    # after a resume-release attestation (the scan gate then skips the row).
    _add_column_if_not_exists(conn, "bridge_sell_locks", "first_release_scan", "TEXT")
    # #5243: the attestation's write time — scan evidence is covered only
    # when it predates this stamp; a timestamp-less clearance covers nothing.
    _add_column_if_not_exists(conn, "bridge_sell_locks", "first_release_scan_at", "TEXT")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_bridge_sell_locks_status ON bridge_sell_locks(status)")
    # #3363: the per-shop quote lookups filter LOWER(shop_ait_address) —
    # an expression index keeps them off a full table scan; the plain
    # status index serves the poll's get_sell_quotes_by_status worklist.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bridge_sell_quotes_shop_status ON bridge_sell_quotes(LOWER(shop_ait_address), status)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bridge_sell_quotes_status ON bridge_sell_quotes(status)")

    # ETH-8 phase 3 (dark): trade settlement ledger. The authoritative state
    # machine for exchange trades — the exchange service only ever *mirrors*
    # the outcome onto its trades row through the internal endpoint. One row
    # per (kind, ref_id): 'trade' rows are keyed by the exchange.db trade id,
    # 'order_refund' rows by the order id whose escrow lock is being returned —
    # +order_id is the order's own lock-remainder refund, −order_id a refund
    # of an inbound lock the order could not take, so a stray lock can never
    # block the owner's remainder refund. Owner-sender inbound refunds whose
    # −order_id slot is already held fall back to a lock-hash-derived ref_id
    # below −2**59 (ETH-JOIN-2): deterministic per lock, disjoint from every
    # order/trade id, and read as an order id by nothing.
    # escrow_out_nonce/escrow_out_tx persist the sweep intent before broadcast
    # (ETH-9 discipline); a broadcast hash is never terminal proof.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS exchange_settlements (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK(kind IN ('trade', 'order_refund')),
            ref_id INTEGER NOT NULL,
            buy_order_id INTEGER,
            sell_order_id INTEGER,
            buyer_address TEXT,
            seller_address TEXT,
            seller_eth_address TEXT,
            amount_ait NUMERIC,
            eth_amount NUMERIC,
            fee_ait NUMERIC,
            status TEXT NOT NULL DEFAULT 'locked',
            eth_tx_hash TEXT,
            release_nonce INTEGER,
            settle_ait_tx_hash TEXT,
            settle_fee_tx_hash TEXT,
            refund_tx_hash TEXT,
            escrow_out_nonce INTEGER,
            escrow_out_tx TEXT,
            sweep_rebroadcasts INTEGER NOT NULL DEFAULT 0,
            sweep_last_height INTEGER,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            released_at TIMESTAMP,
            settled_at TIMESTAMP,
            refunded_at TIMESTAMP,
            lock_tx_hash TEXT,
            resolved_by TEXT,
            resolved_at TIMESTAMP,
            operator_note TEXT,
            UNIQUE(kind, ref_id)
        )
    """)
    # #2888: the inbound escrow lock tx this settlement settles/refunds —
    # the canonical recheck anchor (same role as sell locks' ait_tx_hash).
    _add_column_if_not_exists(conn, "exchange_settlements", "lock_tx_hash", "TEXT")
    # #3114: operator-resolution audit columns — same triple the sell locks
    # carry, so exchange-settlement admin verbs can stamp who/when/why.
    _add_column_if_not_exists(conn, "exchange_settlements", "resolved_by", "TEXT")
    _add_column_if_not_exists(conn, "exchange_settlements", "resolved_at", "TIMESTAMP")
    _add_column_if_not_exists(conn, "exchange_settlements", "operator_note", "TEXT")
    # #3043: re-broadcast budget for the current sweep intent — same
    # escalation bound as the sell lane's column above.
    _add_column_if_not_exists(conn, "exchange_settlements", "sweep_rebroadcasts", "INTEGER NOT NULL DEFAULT 0")
    # #3355: same height high-water mark as the sell lane's column above.
    _add_column_if_not_exists(conn, "exchange_settlements", "sweep_last_height", "INTEGER")
    # #5198: same scan-evidence column as the sell lane.
    _add_column_if_not_exists(conn, "exchange_settlements", "first_release_scan", "TEXT")
    _add_column_if_not_exists(conn, "exchange_settlements", "first_release_scan_at", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exchange_settlements_status ON exchange_settlements(status)")

    # Monitor-private dedupe/audit marks — one row per processed chain
    # artifact (lock:<ait_tx_hash>, credit:<eth_tx_hash>) so the full-history
    # escrow/deposit scans stay cheap across restarts and an unattributable
    # deposit is recorded exactly once.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS exchange_monitor_marks (
            mark TEXT PRIMARY KEY,
            detail TEXT,
            outcome TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # #2918/AUDIT-MONEY-69: tiny key/value state for monitor cursors — the
    # withdraw scan persists its deepest before_id here so a mid-scan RPC
    # failure or the per-poll page cap cannot strand the unscanned tail.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bridge_monitor_state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    # #5020-followup/#5019: the escrow scan's durable inbox — every sealed
    # inflow transfer the scan sees, recorded BEFORE the scan cursor moves,
    # so a lock left for later (depth/503/exception) is retried from this
    # table rather than from the volatile re-check window. Per-lane done
    # flags let the sell and exchange lanes consume independently: the
    # shared cursor may advance past a row one lane has never seen, the
    # inbox never forgets it.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS escrow_scan_inbox (
            tx_hash TEXT PRIMARY KEY,
            tx_json TEXT NOT NULL,
            first_seen_id INTEGER,
            sell_done INTEGER NOT NULL DEFAULT 0,
            exchange_done INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # #5149: per-lane retry state for the inbox backoff — a persistently
    # failing row must age out of the consumption window instead of
    # blocking newer locks forever. last_attempt is sqlite datetime('now')
    # format so the due-selection can compare in SQL.
    _add_column_if_not_exists(conn, "escrow_scan_inbox", "sell_attempts", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_not_exists(conn, "escrow_scan_inbox", "sell_last_attempt", "TEXT")
    _add_column_if_not_exists(conn, "escrow_scan_inbox", "exchange_attempts", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_not_exists(conn, "escrow_scan_inbox", "exchange_last_attempt", "TEXT")

    # B13/BR-6: the outbound-ETH ledger lives in this shared file too — the
    # monitor writes it, either service may bootstrap it first. Same DDL as
    # bridge_monitor/storage.py.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bridge_outbound (
            tx_hash       TEXT PRIMARY KEY,
            to_address    TEXT NOT NULL,
            value_eth     NUMERIC NOT NULL,
            value_wei     TEXT,
            gas_wei       INTEGER,
            block_height  INTEGER NOT NULL,
            kind          TEXT NOT NULL,
            matched_deposit_tx TEXT,
            note          TEXT,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Expression index keeps the public by-recipient lookup off a full table
    # scan; the query stays LOWER() = LOWER() so either service's stored
    # casing matches.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eth_deposits_recipient_lower ON eth_deposits(LOWER(recipient))")

    # Same treatment for get_deposit_by_tx_hash (#3324): its
    # WHERE lower(tx_hash) IN (?, ?) cannot use the tx_hash UNIQUE index,
    # so every per-hash route and every scanned tx full-scanned the table.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_eth_deposits_tx_hash_lower ON eth_deposits(LOWER(tx_hash))")
    _canon_withdrawal_tx_hashes(conn)  # #3341

    conn.commit()
    conn.close()


def _qident(name: str) -> str:
    """Quote a schema identifier (column/table name) for DDL."""
    return '"' + name.replace('"', '""') + '"'


def _unique_index_columns(cursor: sqlite3.Cursor, table: str) -> dict[str, list[str]]:
    """Unique non-partial indexes on ``table`` → their column names.

    Unique indexes/constraints (eth_deposits.tx_hash) must survive a table
    rebuild — the autoindexes die with the old table. Partial indexes are
    skipped (none exist today).
    """
    cursor.execute(f"PRAGMA index_list({_qident(table)})")
    out: dict[str, list[str]] = {}
    for row in cursor.fetchall():
        if not (row[2] and not row[4]):
            continue
        cursor.execute(f"PRAGMA index_info({_qident(row[1])})")
        out[row[1]] = [r[2] for r in cursor.fetchall() if r[2] is not None]
    return out


def _numeric_column_defs(columns: list, numeric_cols: set[str]) -> tuple[list[str], list[str]]:
    """Build CREATE TABLE column defs from PRAGMA rows; REAL→NUMERIC on
    ``numeric_cols``. Returns (defs, pk_column_names)."""
    defs: list[str] = []
    pk_cols: list[str] = []
    for _cid, name, ctype, notnull, dflt, pk in columns:
        new_type = "NUMERIC" if name in numeric_cols and ctype.upper() == "REAL" else ctype
        parts = [_qident(name)]
        if new_type:
            parts.append(new_type)
        if notnull:
            parts.append("NOT NULL")
        if dflt is not None:
            parts.append(f"DEFAULT {dflt}")
        if pk:
            pk_cols.append(name)
        defs.append(" ".join(parts))
    return defs, pk_cols


def _rebuild_table_numeric(cursor: sqlite3.Cursor, table: str, numeric_cols: set[str]) -> None:
    """Rebuild ``table`` swapping REAL→NUMERIC on ``numeric_cols``.

    Every existing column is copied verbatim (#3322 — the old code
    recreated eth_deposits with only the 9 original columns and silently
    dropped recipient, ait_tx_hash, owner, signed_tx, … to NULL), unique
    indexes/constraints are re-created on the new table, and the whole
    migration runs inside the caller's single transaction so a crash
    cannot leave an orphaned ``_old_<table>``.
    """
    cursor.execute(f"PRAGMA table_info({_qident(table)})")
    columns = cursor.fetchall()
    if not columns:
        return
    if not any(col[2].upper() == "REAL" for col in columns):
        return

    index_columns = _unique_index_columns(cursor, table)

    temp_name = f"_old_{table}"
    cursor.execute(f"ALTER TABLE {_qident(table)} RENAME TO {_qident(temp_name)}")

    defs, pk_cols = _numeric_column_defs(columns, numeric_cols)
    if pk_cols:
        defs.append("PRIMARY KEY (" + ", ".join(_qident(c) for c in pk_cols) + ")")

    col_list = ", ".join(_qident(col[1]) for col in columns)
    cursor.execute(f"CREATE TABLE {_qident(table)} ({', '.join(defs)})")
    # temp_name/col list are built from PRAGMA table_info of the table being
    # migrated — schema-internal names, never external input.
    cursor.execute(f"INSERT INTO {_qident(table)} SELECT {col_list} FROM {_qident(temp_name)}")  # nosec
    for i, idx in enumerate(index_columns):
        idx_cols = ", ".join(_qident(c) for c in index_columns[idx])
        cursor.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{table}_{i} ON {_qident(table)}({idx_cols})")  # nosec
    cursor.execute(f"DROP TABLE {_qident(temp_name)}")


def _migrate_real_to_numeric(conn: sqlite3.Connection) -> None:
    """Migrate eth_deposits and price_history from REAL to NUMERIC affinity.

    Both rebuilds run inside ONE explicit transaction (#3322): Python's
    sqlite3 legacy mode autocommits each DDL statement, so the old
    sequence could die between RENAME and CREATE and leave
    ``_old_eth_deposits`` orphaned with the live table gone.
    """
    cursor = conn.cursor()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, numeric_cols in [
            ("eth_deposits", {"amount_eth", "amount_ait"}),
            ("price_history", {"eth_usd_price", "eth_eur_price", "exchange_rate_usd", "exchange_rate_eur"}),
        ]:
            _rebuild_table_numeric(cursor, table, numeric_cols)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Compatibility facade — the per-table modules below
# ---------------------------------------------------------------------------
#
# This module stays the single import target every caller (and every test)
# already uses: ``DB_PATH``, ``_connect_db`` and the schema (``init_db``) live
# here, and the domain modules import those helpers back from this module —
# which is why they can only be pulled in lazily, after this module is fully
# initialized (PEP 562 ``__getattr__``; same pattern as
# coordinator_api.services). ``patch("...bridge_db.DB_PATH")`` keeps working
# because ``_connect_db`` resolves ``DB_PATH`` in *this* module's globals.
#
# tests/ops/test_bridge_deposits_db_env.py also execs this file standalone
# via importlib — keep top-level imports light and never import the
# submodules eagerly.

_NAME_TO_MODULE = {
    # eth_deposits rows + status vocabulary
    "insert_deposit": "bridge_db_deposits",
    "insert_exchange_prepay_deposit": "bridge_db_deposits",
    "get_exchange_prepay_eth_reserve": "bridge_db_deposits",
    "get_pending_deposits": "bridge_db_deposits",
    "_ETH_DEPOSIT_STATUSES": "bridge_db_deposits",
    "update_deposit_status": "bridge_db_deposits",
    "update_deposit_tx_hash": "bridge_db_deposits",
    "claim_deposit_mint": "bridge_db_deposits",
    "get_deposit_by_tx_hash": "bridge_db_deposits",
    "get_deposit_by_id": "bridge_db_deposits",
    "get_all_deposits": "bridge_db_deposits",
    "get_deposits_by_recipient": "bridge_db_deposits",
    "get_deposits_by_status": "bridge_db_deposits",
    "get_verified_mint_rows": "bridge_db_deposits",
    "sum_pending_mint_ait": "bridge_db_deposits",
    "get_monitor_state": "bridge_db_deposits",
    "set_monitor_state": "bridge_db_deposits",
    "get_deposit_scan_cursor": "bridge_db_deposits",
    "set_deposit_scan_cursor": "bridge_db_deposits",
    # eth_withdrawals + release-attempt audit
    "insert_withdrawal": "bridge_db_withdrawals",
    "get_unresolved_withdrawals": "bridge_db_withdrawals",
    "get_other_refund_tx_hashes": "bridge_db_withdrawals",
    "get_other_eth_tx_hashes": "bridge_db_withdrawals",
    "get_withdrawal_by_ait_tx_hash": "bridge_db_withdrawals",
    "get_pending_withdrawals": "bridge_db_withdrawals",
    "get_pending_release_withdrawals": "bridge_db_withdrawals",
    "get_resumable_withdrawals": "bridge_db_withdrawals",
    "get_awaiting_depth_withdrawals": "bridge_db_withdrawals",
    "update_withdrawal_block": "bridge_db_withdrawals",
    "update_withdrawal_pricing": "bridge_db_withdrawals",
    "get_all_withdrawals": "bridge_db_withdrawals",
    "get_withdrawals_by_status": "bridge_db_withdrawals",
    "count_withdrawals": "bridge_db_withdrawals",
    "_WITHDRAWAL_STATUSES": "bridge_db_withdrawals",
    "update_withdrawal_status": "bridge_db_withdrawals",
    "set_withdrawal_refund_intent": "bridge_db_withdrawals",
    "get_refund_interrupted_withdrawals": "bridge_db_withdrawals",
    "get_unrefunded_failed_withdrawals": "bridge_db_withdrawals",
    "get_unrefunded_rejected_withdrawals": "bridge_db_withdrawals",
    "release_failure_outcome_label": "bridge_db_withdrawals",
    "_WITHDRAWAL_ETH_COMMITTED_STATUSES": "bridge_db_withdrawals",
    "get_withdrawal_eth_committed_since": "bridge_db_withdrawals",
    "get_withdraw_scan_cursor": "bridge_db_withdrawals",
    "set_withdraw_scan_cursor": "bridge_db_withdrawals",
    "record_release_attempt": "bridge_db_withdrawals",
    "update_release_attempt": "bridge_db_withdrawals",
    "get_release_attempts": "bridge_db_withdrawals",
    # bridge_sell_quotes / bridge_sell_locks
    "_SELL_QUOTE_KEYS": "bridge_db_sell",
    "get_sell_eth_tx_hashes": "bridge_db_sell",
    "_SELL_LOCK_KEYS": "bridge_db_sell",
    "_SELL_RESERVE_STATUSES": "bridge_db_sell",
    "_SELL_ETH_PROVEN_ABSENT_STATUSES": "bridge_db_sell",
    "_SELL_OPEN_STATUSES": "bridge_db_sell",
    "_SELL_LOCK_STATUSES": "bridge_db_sell",
    "_SELL_TERMINAL_STATUSES": "bridge_db_sell",
    "insert_sell_quote": "bridge_db_sell",
    "insert_sell_quote_capped": "bridge_db_sell",
    "purge_old_sell_quotes": "bridge_db_sell",
    "get_sell_quote": "bridge_db_sell",
    "get_all_sell_quotes": "bridge_db_sell",
    "count_open_sell_quotes": "bridge_db_sell",
    "get_latest_sell_quote_by_shop": "bridge_db_sell",
    "update_sell_quote_status": "bridge_db_sell",
    "insert_sell_lock": "bridge_db_sell",
    "get_sell_lock_by_ait_tx_hash": "bridge_db_sell",
    "get_sell_lock_by_id": "bridge_db_sell",
    "get_sell_lock_by_quote_id": "bridge_db_sell",
    "get_sell_lock_bound_to_quote": "bridge_db_sell",
    "get_sell_quotes_by_status": "bridge_db_sell",
    "get_sell_locks_by_status": "bridge_db_sell",
    "get_open_sell_locks": "bridge_db_sell",
    "get_sell_inflight_sweep": "bridge_db_sell",
    "get_all_sell_locks": "bridge_db_sell",
    "update_sell_lock_status": "bridge_db_sell",
    "update_sell_lock_block": "bridge_db_sell",
    "get_sell_pending_eth_reserve": "bridge_db_sell",
    "get_sell_eth_committed_since": "bridge_db_sell",
    # exchange_settlements + exchange_monitor_marks
    "_EXCHANGE_SETTLEMENT_STATUSES": "bridge_db_settlement",
    "get_exchange_eth_tx_hashes": "bridge_db_settlement",
    "_EXCHANGE_SETTLEMENT_OPEN_STATUSES": "bridge_db_settlement",
    "_EXCHANGE_SETTLEMENT_INFLIGHT_SWEEP_STATUSES": "bridge_db_settlement",
    "_EXCHANGE_SETTLEMENT_RESERVE_STATUSES": "bridge_db_settlement",
    "exchange_escrow_inflight_blocker": "bridge_db_settlement",
    "insert_exchange_settlement": "bridge_db_settlement",
    "insert_order_refund_with_lock_mark": "bridge_db_settlement",
    "find_order_refund_by_lock_tx_hash": "bridge_db_settlement",
    "resolve_exchange_settlement_guarded": "bridge_db_settlement",
    "_row_to_settlement": "bridge_db_settlement",
    "_SETTLEMENT_SELECT_COLS": "bridge_db_settlement",
    "get_exchange_settlement": "bridge_db_settlement",
    "find_exchange_settlements": "bridge_db_settlement",
    "get_open_exchange_settlements": "bridge_db_settlement",
    "get_exchange_inflight_sweep": "bridge_db_settlement",
    "get_exchange_pending_eth_reserve": "bridge_db_settlement",
    "_EXCHANGE_ETH_PROVEN_ABSENT_STATUSES": "bridge_db_settlement",
    "exchange_trade_ids_in_eth_reserve": "bridge_db_settlement",
    "_EXCHANGE_ETH_COMMITTED_STATUSES": "bridge_db_settlement",
    "get_exchange_eth_committed_since": "bridge_db_settlement",
    "list_exchange_settlements": "bridge_db_settlement",
    "update_exchange_settlement": "bridge_db_settlement",
    "escrow_inbox_backlog": "bridge_db_settlement",
    "get_escrow_inbox_pending": "bridge_db_settlement",
    "record_escrow_inbox_attempt": "bridge_db_settlement",
    "insert_monitor_mark": "bridge_db_settlement",
    "update_exchange_settlement_inflight_guarded": "bridge_db_settlement",
    "update_sell_lock_status_inflight_guarded": "bridge_db_sell",
    "mark_escrow_inbox_done": "bridge_db_settlement",
    "upsert_escrow_scan_inbox": "bridge_db_settlement",
    "delete_monitor_mark": "bridge_db_settlement",
    "update_monitor_mark": "bridge_db_settlement",
    "upsert_monitor_mark": "bridge_db_settlement",
    "monitor_mark": "bridge_db_settlement",
    "monitor_marks_with_prefix": "bridge_db_settlement",
}

# Public surface for ``from wallet_app.bridge.bridge_db import *`` — core
# names plus every public name the submodules moved out (the names are
# statically bound under TYPE_CHECKING above, so this literal is checkable).
__all__ = [
    "DB_PATH",
    "default_db_path",
    "init_db",
    "try_eth_release_lock",
    "release_eth_release_lock",
    "eth_release_lock_holder_pid",
    "insert_deposit",
    "insert_exchange_prepay_deposit",
    "get_exchange_prepay_eth_reserve",
    "get_pending_deposits",
    "update_deposit_status",
    "update_deposit_tx_hash",
    "get_deposit_by_tx_hash",
    "get_deposit_by_id",
    "get_all_deposits",
    "get_deposits_by_recipient",
    "get_deposit_scan_cursor",
    "set_deposit_scan_cursor",
    "insert_withdrawal",
    "get_withdrawal_by_ait_tx_hash",
    "get_pending_withdrawals",
    "get_refund_interrupted_withdrawals",
    "get_exchange_eth_tx_hashes",
    "get_sell_eth_tx_hashes",
    "get_unresolved_withdrawals",
    "get_other_refund_tx_hashes",
    "get_other_eth_tx_hashes",
    "get_unrefunded_failed_withdrawals",
    "get_unrefunded_rejected_withdrawals",
    "get_pending_release_withdrawals",
    "get_resumable_withdrawals",
    "get_awaiting_depth_withdrawals",
    "update_withdrawal_block",
    "update_withdrawal_pricing",
    "get_all_withdrawals",
    "update_withdrawal_status",
    "set_withdrawal_refund_intent",
    "get_withdrawal_eth_committed_since",
    "get_withdraw_scan_cursor",
    "set_withdraw_scan_cursor",
    "record_release_attempt",
    "update_release_attempt",
    "get_release_attempts",
    "insert_sell_quote",
    "purge_old_sell_quotes",
    "get_sell_quote",
    "get_all_sell_quotes",
    "count_open_sell_quotes",
    "get_latest_sell_quote_by_shop",
    "update_sell_quote_status",
    "insert_sell_lock",
    "get_sell_lock_by_ait_tx_hash",
    "get_sell_lock_by_id",
    "get_sell_lock_by_quote_id",
    "get_sell_lock_bound_to_quote",
    "get_sell_quotes_by_status",
    "get_sell_locks_by_status",
    "get_open_sell_locks",
    "get_sell_inflight_sweep",
    "get_all_sell_locks",
    "update_sell_lock_status",
    "update_sell_lock_block",
    "get_sell_pending_eth_reserve",
    "get_sell_eth_committed_since",
    "exchange_escrow_inflight_blocker",
    "insert_exchange_settlement",
    "insert_order_refund_with_lock_mark",
    "find_order_refund_by_lock_tx_hash",
    "resolve_exchange_settlement_guarded",
    "get_exchange_settlement",
    "find_exchange_settlements",
    "get_open_exchange_settlements",
    "get_exchange_inflight_sweep",
    "get_exchange_pending_eth_reserve",
    "exchange_trade_ids_in_eth_reserve",
    "get_exchange_eth_committed_since",
    "list_exchange_settlements",
    "update_exchange_settlement",
    "escrow_inbox_backlog",
    "get_escrow_inbox_pending",
    "record_escrow_inbox_attempt",
    "insert_monitor_mark",
    "update_exchange_settlement_inflight_guarded",
    "update_sell_lock_status_inflight_guarded",
    "mark_escrow_inbox_done",
    "upsert_escrow_scan_inbox",
    "delete_monitor_mark",
    "update_monitor_mark",
    "upsert_monitor_mark",
    "monitor_mark",
    "monitor_marks_with_prefix",
]

_PACKAGE = __name__.rpartition(".")[0] or "wallet_app.bridge"


def __getattr__(name: str) -> Any:
    """Lazily re-export a name that lives in a ``bridge_db_<domain>`` module."""
    from importlib import import_module

    module = _NAME_TO_MODULE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", _PACKAGE), name)
    globals()[name] = value
    return value
