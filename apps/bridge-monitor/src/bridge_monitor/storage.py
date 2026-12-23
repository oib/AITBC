"""SQLite storage for bridge deposit tracking.

Writes into ``eth_deposits`` — the same table the wallet service reads for
/v1/bridge/* routes and the public website. Column names differ between the
two services' vocabularies, so every query aliases the wallet schema back to
the monitor's field names; callers see one consistent dict shape.
"""

import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Collection
from contextlib import closing
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from typing import Any


# AITBC_DATA_DIR wins over the operator-facing DATA_DIR override (admin.py
# documents bare DATA_DIR for pointing admin commands at a copied DB): the
# namespaced var is what test isolation and service env files set, so a suite
# must bind the scratch dir, not the live deposits file.
def _resolve_paths() -> tuple[str, str]:
    data_dir = os.getenv("AITBC_DATA_DIR", os.getenv("DATA_DIR", "/var/lib/aitbc"))
    db_path = (os.getenv("BRIDGE_DEPOSITS_DB") or "").strip() or os.path.join(data_dir, "data", "bridge_deposits.db")
    return data_dir, db_path


DATA_DIR, DB_PATH = _resolve_paths()


_PATH_ENV_VARS = ("BRIDGE_DEPOSITS_DB", "AITBC_DATA_DIR", "DATA_DIR")


def refresh_paths(applied_env: dict[str, str] | None = None) -> None:
    """Re-resolve ``DATA_DIR``/``DB_PATH`` from the environment (#3699).

    The module-level constants are computed once at import, but
    ``bridge_monitor.admin`` loads ``--env-file`` *after* importing this
    module — without a refresh an env-file ``BRIDGE_DEPOSITS_DB`` /
    ``AITBC_DATA_DIR`` / ``DATA_DIR`` is silently ignored and admin
    commands hit the default (live) ledger. Every storage function reads
    these globals at call time, so rebinding them here is sufficient.

    ``applied_env`` is the set of variables the env file actually
    populated (``_load_env_file``'s return). When it contains no path
    variable the refresh is a no-op — an env file that only carries
    keys/oracle settings must not clobber a ``DB_PATH`` pinned by the
    caller (tests, embeds). ``None`` forces an unconditional re-resolve.
    """
    global DATA_DIR, DB_PATH
    if applied_env is not None and not any(k in applied_env for k in _PATH_ENV_VARS):
        return
    DATA_DIR, DB_PATH = _resolve_paths()


def try_admin_lock() -> int | None:
    """Exclusive non-blocking flock on ``<ledger>.admin.lock``.

    The payout slot's one-envelope-in-flight rule is check-then-act: the
    in-flight probe and the SUBMITTED row write must not interleave with
    another writer's. Admin mutations (``admin.py``) hold this lock for
    their whole command; the monitor sweep takes it around its own
    payout decision+submit so a ``manual-payout`` cannot race a sweep
    payout onto the same nonce. The lock file derives from ``DB_PATH``
    at call time, so ``BRIDGE_DEPOSITS_DB``/``DATA_DIR`` overrides (and
    test monkeypatching) relocate it with the ledger.

    Returns the lock fd (close to release) or None when the lock is
    unavailable — another holder has it, or the file cannot be opened at
    all (e.g. a root:root 0600 file left by a root-run admin command, #3698).
    Both cases mean "defer": the sweep retries next cycle and one-shot
    admin commands refuse outright. An unopenable lock additionally raises
    a throttled CRITICAL naming the path and owner — it used to raise
    OSError through the payout paths, burning deposit retry budgets.
    """
    import fcntl

    lock_path = f"{DB_PATH}.admin.lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        _alert_admin_lock_unopenable(lock_path, e)
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


_ADMIN_LOCK_ALERT_INTERVAL_S = 300.0
_admin_lock_alert_last: dict[str, float] = {}


def _alert_admin_lock_unopenable(lock_path: str, err: OSError) -> None:
    """Throttled CRITICAL for an unopenable admin lock (#3698): the file
    may be owned by another uid with mode 0600, which no amount of retry
    fixes — an operator has to chown/chmod it."""
    now = time.monotonic()
    if now - _admin_lock_alert_last.get(lock_path, -_ADMIN_LOCK_ALERT_INTERVAL_S) < _ADMIN_LOCK_ALERT_INTERVAL_S:
        return
    _admin_lock_alert_last[lock_path] = now
    owner = "unknown"
    try:
        import pwd

        owner = pwd.getpwuid(os.stat(lock_path).st_uid).pw_name
    except (ImportError, KeyError, OSError):
        pass
    logging.getLogger(__name__).critical(
        "ALERT: admin lock %s cannot be opened (%s: %s, owner %s) — payout paths will defer every cycle until it is fixed",
        lock_path,
        err.__class__.__name__,
        err,
        owner,
    )


class BridgeDepositStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    PENDING_RETRY = "pending_retry"
    SUBMITTED = "submitted"
    COMPLETED = "completed"
    FAILED = "failed"
    # Terminal write-off: funds received but deliberately unsettled
    # (e.g. deposit to a keyless wallet on testnet). error_message is
    # mandatory — a write-off without a written reason is rejected.
    WRITTEN_OFF = "written_off"
    # Terminal funding: ETH sent to the bridge wallet from a whitelisted
    # operator funding source (BRIDGE_FUNDING_SOURCES). Recorded in the
    # ledger for the audit trail but owed no payout.
    FUNDING = "funding"
    # Terminal prepay: ETH carrying an EXCHANGE_DEPOSIT:<addr> tag — routed
    # to the buyer's prepaid exchange balance by the wallet-side settlement
    # monitor (ETH-8 phase 3), never minted as AIT. Only written under
    # EXCHANGE_SETTLEMENT_ENABLED; outside the payout vocabulary so no
    # poll can pick it up.
    EXCHANGE_PREPAY = "exchange_prepay"


# eth_deposits status vocabulary map (#1919 ETH-DEPOSITS-VOCAB-1) — this
# table is shared with wallet_app.bridge.bridge_db, whose
# _ETH_DEPOSIT_STATUSES vocabulary is
# {pending, verified, completed, exchange_prepay, rejected, failed}.
# The two vocabularies overlap only partially:
#   shared:        pending, completed, failed, exchange_prepay
#   monitor-only:  processing, pending_retry, submitted, written_off, funding
#   wallet-only:   verified, minting, rejected
# 'verified' means the wallet auto-mint verify CAS already won — its
# TRANSFER may be in flight or may already have landed, so the monitor
# must NEVER pay or retry these rows (double-mint). 'minting' (#4407) is
# the same mint-in-flight state after the single-writer claim. 'rejected'
# is the wallet's operator-terminal state. None belongs to a monitor
# worklist; the stranded-row detector below is the visibility net.
#
# Row ownership (#3040): the wallet watcher writes its rows with
# owner='wallet' and this monitor writes owner='monitor' (NULL on rows
# that predate the column). 'pending' is the wallet's own insert state —
# the status alone cannot prove which service created a row, so the
# scan-side adoption in main._handle_existing_deposit adopts a 'pending'
# row ONLY when owner='monitor'. Legacy NULL-owner rows in the
# monitor-only statuses (processing/pending_retry — the wallet vocabulary
# cannot produce them) still recover; a NULL 'pending' row is ambiguous
# and is left for the stranded detector / operator.
#
# Terminal for every worklist — settled, or deliberately unresolved
# (includes the wallet side's 'rejected').
DEPOSIT_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        BridgeDepositStatus.COMPLETED.value,
        BridgeDepositStatus.FAILED.value,
        BridgeDepositStatus.WRITTEN_OFF.value,
        BridgeDepositStatus.FUNDING.value,
        BridgeDepositStatus.EXCHANGE_PREPAY.value,
        "rejected",
    }
)
# Owned by an active monitor worklist — the retry queue reads
# PENDING_RETRY and the seal sweep reads SUBMITTED. Old rows in these
# statuses are covered by the queue-depth / stuck-payout alerts, not the
# stranded detector.
DEPOSIT_WORKLIST_STATUSES: frozenset[str] = frozenset(
    {
        BridgeDepositStatus.PENDING_RETRY.value,
        BridgeDepositStatus.SUBMITTED.value,
    }
)
# Wallet-side lifecycle states: outside BridgeDepositStatus entirely.
# 'verified' is a mint-in-flight intermediate (possibly already paid
# wallet-side); 'minting' is the same state after the #4407 single-writer
# claim — a CLI mint-ait or auto-mint holds it and its TRANSFER may be in
# flight or landed; 'rejected' is operator-terminal. The monitor treats
# all three as foreign-owned — never pays, never retries — and the
# stranded detector alerts when one outlives its horizon.
WALLET_LIFECYCLE_STATUSES: frozenset[str] = frozenset({"verified", "minting", "rejected"})


def _coerce_deposit_status(status: object) -> BridgeDepositStatus:
    """Normalize a status write to the enum (#1919).

    Accepts a BridgeDepositStatus member or its ``.value`` string;
    rejects anything outside the monitor vocabulary — including the
    wallet-side states 'verified'/'rejected', which would park the row
    outside every worklist with no owner. Lookup is by value, not
    isinstance, so a member of a reloaded module generation still
    coerces (StrEnum members compare as their value string).
    """
    try:
        return BridgeDepositStatus(status)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        raise ValueError(f"monitor writes only BridgeDepositStatus values, got {status!r}") from None


def valid_ait_recipient(addr: object) -> bool:
    """True when the value is a syntactically valid AIT recipient address."""
    return (
        isinstance(addr, str)
        and addr.startswith("0x")
        and len(addr) == 42
        and all(c in "0123456789abcdefABCDEF" for c in addr[2:])
    )


# SELECT projection shared by every read: wallet column -> monitor key.
_DEPOSIT_SELECT = """
    SELECT id,
           tx_hash        AS eth_tx_hash,
           from_address   AS eth_from_address,
           amount_eth     AS eth_amount,
           recipient      AS ait_recipient,
           amount_ait     AS ait_amount,
           eth_usd_price,
           ait_usd_price,
           ait_tx_hash,
           envelope_hash,
           signed_tx,
           submitted_height,
           rebroadcast_count,
           status,
           created_at,
           completed_at   AS processed_at,
           verified_at,
           error_message,
           retry_count,
           next_retry_at,
           deposit_address,
           owner
    FROM eth_deposits
"""


def _migrate_outbound_wei_to_text(conn: sqlite3.Connection) -> None:
    """Rebuild bridge_outbound when value_wei carries INTEGER affinity (#5023).

    SQLite type affinity is fixed at table creation: a column declared
    INTEGER stays INTEGER no matter what later DDL says, and an exact wei
    value above 2**63-1 (~9.2 ETH) overflows the Python binding on insert —
    the overflow escaped the scan loop and stalled the deposit scan for
    good. The only way forward is a table rebuild: rename the legacy table,
    recreate with value_wei TEXT, copy verbatim (integers land as their
    decimal text, NULLs stay NULL), drop the original. tx_hash is the
    declared PRIMARY KEY, so the new table carries its own autoindex.

    The whole rebuild runs inside ONE explicit transaction — legacy sqlite3
    autocommits DDL (#3322), so a crash between the RENAME and the CREATE
    would otherwise orphan the data under ``_old_bridge_outbound``.
    """
    decl = {row[1]: (row[2] or "").upper() for row in conn.execute("PRAGMA table_info(bridge_outbound)")}
    if "value_wei" not in decl or decl["value_wei"] == "TEXT":
        return
    columns = [row[1] for row in conn.execute("PRAGMA table_info(bridge_outbound)")]
    col_list = ", ".join(columns)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE bridge_outbound RENAME TO _old_bridge_outbound")
        conn.execute("""
            CREATE TABLE bridge_outbound (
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
        # col_list is built from PRAGMA table_info of the table being
        # migrated — schema-internal names, never external input. The
        # explicit target column list keeps the copy correct when a legacy
        # table lacks trailing columns added by later versions.
        conn.execute(f"INSERT INTO bridge_outbound ({col_list}) SELECT {col_list} FROM _old_bridge_outbound")  # nosec
        conn.execute("DROP TABLE _old_bridge_outbound")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def init_db() -> None:
    """Initialize bridge deposits database."""
    canonical_dir = os.path.realpath(os.path.join(DATA_DIR, "data"))
    if not os.path.realpath(DB_PATH).startswith(canonical_dir + os.sep):
        logging.getLogger(__name__).warning(
            "bridge ledger path %s is outside %s — expected under DATA_DIR/data; check BRIDGE_DEPOSITS_DB",
            DB_PATH,
            canonical_dir,
        )
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    with closing(_connect_db()) as conn:
        cursor = conn.cursor()

        # Full column set — identical to wallet_app.bridge.bridge_db.init_db.
        # The monitor's extra lifecycle columns (error_message, retry fields,
        # usd prices) live on the shared table so either service can migrate
        # an older DB forward; the wallet runs the same ALTERs on its side.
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

        # PRAGMA-first migration: "database is locked" is also an
        # OperationalError, so swallowing ALTER errors wholesale can leave a
        # column missing — after which every deposit read fails until restart.
        # Check columns up front, and on failure re-check before forgiving.
        cursor.execute("PRAGMA table_info(eth_deposits)")
        columns = {row[1] for row in cursor.fetchall()}
        for column, col_type in [
            ("eth_usd_price", "TEXT"),
            ("ait_usd_price", "TEXT"),
            ("error_message", "TEXT"),
            ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("next_retry_at", "TEXT"),
            # SUBMITTED-era lifecycle columns: the signed payout envelope is
            # stored before it is broadcast so a crash can never orphan it.
            ("signed_tx", "TEXT"),
            # envelope_hash is the payout hash derived from the stored
            # signed envelope; ait_tx_hash is what the chain knows (server
            # canonical if the RPC reported a different normalization).
            ("envelope_hash", "TEXT"),
            ("submitted_height", "INTEGER"),
            ("rebroadcast_count", "INTEGER NOT NULL DEFAULT 0"),
            # B13: the bridge wallet that received the deposit. NULL on
            # pre-column rows — reported "address unknown" by the reconcile
            # and treated as the configured current wallet. No backfill.
            ("deposit_address", "TEXT"),
            # #3040: row ownership — 'monitor' | 'wallet' | NULL (legacy,
            # ambiguous). The wallet side runs the same ALTER on its own
            # init_db, so whichever service starts first migrates the
            # shared table forward.
            ("owner", "TEXT"),
        ]:
            if column in columns:
                continue
            try:
                cursor.execute(f"ALTER TABLE eth_deposits ADD COLUMN {column} {col_type}")
            except sqlite3.OperationalError:
                cursor.execute("PRAGMA table_info(eth_deposits)")
                if column not in {row[1] for row in cursor.fetchall()}:
                    raise

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bridge_cursor (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
        """)

        # B13/BR-6: outbound ETH legs (refunds, withdrawals, gas) — additive
        # table written at the ``from == bridge_eth_address`` scan branch so
        # the reconcile can close the books from the ledger alone instead of
        # an operator-supplied --onchain document. See the bridge
        # outbound-ledger migration runbook in the companion aitbc-ops repo.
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

        # value_wei is the exact integer leg as decimal TEXT (#5023): an
        # SQLite INTEGER binding overflows above 2**63-1 (~9.2 ETH in wei),
        # and affinity is fixed at CREATE time — legacy INTEGER tables are
        # rebuilt forward by _migrate_outbound_wei_to_text below. value_eth's
        # NUMERIC affinity stores REAL, so sub-wei precision is already gone
        # there (#2927).
        cursor.execute("PRAGMA table_info(bridge_outbound)")
        outbound_columns = {row[1] for row in cursor.fetchall()}
        if "value_wei" not in outbound_columns:
            try:
                cursor.execute("ALTER TABLE bridge_outbound ADD COLUMN value_wei TEXT")
            except sqlite3.OperationalError:
                cursor.execute("PRAGMA table_info(bridge_outbound)")
                if "value_wei" not in {row[1] for row in cursor.fetchall()}:
                    raise

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_eth_deposits_tx_hash ON eth_deposits(tx_hash)
        """)

        # Shared key/value state — same DDL as the wallet side's
        # bridge_db.init_db; either service may bootstrap it first. The
        # monitor publishes its payout account here so the wallet's
        # auto-mint path can detect a shared nonce space (#2831).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bridge_monitor_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_eth_deposits_status ON eth_deposits(status)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_eth_deposits_next_retry ON eth_deposits(next_retry_at)
        """)

        conn.commit()

        # After the CREATE/ALTER section so the table definitely exists:
        # fresh databases are created TEXT and this no-ops; legacy INTEGER
        # tables are rebuilt forward with rows preserved (#5023).
        _migrate_outbound_wei_to_text(conn)


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """WAL + busy_timeout parity with the wallet's bridge_db._connect_db and
    aitbc_chain.database._set_sqlite_pragmas — this file has two writer
    services and previously ran rollback-journal mode (#1559).
    busy_timeout is per-connection; journal_mode is persistent but
    re-asserting it on an already-WAL file is a no-op read."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")


def _connect_db() -> sqlite3.Connection:
    """Open a bridge deposits connection with the shared WAL pragmas."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    _apply_pragmas(conn)
    return conn


def _db_connection() -> sqlite3.Connection:
    """Get a fresh database connection with row factory enabled."""
    conn = _connect_db()
    conn.row_factory = sqlite3.Row
    return conn


def create_deposit(
    eth_tx_hash: str,
    eth_from_address: str,
    eth_amount: str,
    ait_recipient: str,
    status: BridgeDepositStatus = BridgeDepositStatus.PENDING,
    deposit_address: str | None = None,
) -> str | None:
    """Create a new bridge deposit record.

    amount_ait starts at '0' — the oracle-priced value lands via
    update_deposit once crediting is attempted. Returns the generated id,
    or None when the tx hash is already recorded.

    ``eth_tx_hash`` is stored canonicalized — both deposit writers (this
    monitor's unprefixed ``tx.hash.hex()`` and the wallet-side monitor's
    ``0x``-prefixed RPC hash) must land on one key or the UNIQUE dedupe
    lets the same deposit pay twice (issue #668). ``status`` must be a
    BridgeDepositStatus — the monitor never writes wallet-vocabulary
    states ('verified', 'rejected'); a stray string would park the row
    outside every worklist with no owner (#1919). Every row this service
    inserts is stamped owner='monitor' (#3040): 'pending' alone cannot
    prove which of the two deposit watchers created a row, and the scan
    side adopts pending rows into the payout pipeline only on that mark.
    """
    status = _coerce_deposit_status(status)
    eth_tx_hash = canon_tx_hash(eth_tx_hash)
    deposit_id = f"deposit_{uuid.uuid4().hex[:8]}"
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()

        try:
            # UNIQUE(tx_hash) is case-sensitive under SQLite's BINARY
            # collation: a legacy mixed-case row and this canonical insert
            # of the same deposit would BOTH land, and the two services
            # could then pay their own row (#2823). The WHERE NOT EXISTS
            # makes the dedupe check case-insensitive and atomic within the
            # write — rowcount 0 means the deposit is already recorded.
            cursor.execute(
                """
                INSERT INTO eth_deposits
                (id, tx_hash, from_address, recipient, amount_eth, amount_ait, status, created_at, deposit_address, owner)
                SELECT ?, ?, ?, ?, ?, '0', ?, ?, ?, 'monitor'
                WHERE NOT EXISTS (
                    SELECT 1 FROM eth_deposits WHERE lower(tx_hash) IN (?, ?)
                )
                """,
                (
                    deposit_id,
                    eth_tx_hash,
                    eth_from_address,
                    ait_recipient,
                    eth_amount,
                    status,
                    datetime.now(UTC).isoformat(),
                    deposit_address,
                    *_tx_hash_keys(eth_tx_hash),
                ),
            )
            conn.commit()
            if cursor.rowcount == 0:
                # Transaction already exists (any case spelling)
                return None
            return deposit_id
        except sqlite3.IntegrityError:
            # Transaction already exists
            return None


# Fields a caller may explicitly reset to NULL via update_deposit(clear_fields=).
# Passing None as a value never clears a column — it means "no change".
_CLEARABLE_COLUMNS: dict[str, str] = {
    "ait_amount": "amount_ait",
    "eth_usd_price": "eth_usd_price",
    "ait_usd_price": "ait_usd_price",
    "ait_tx_hash": "ait_tx_hash",
    "error_message": "error_message",
    "next_retry_at": "next_retry_at",
    "signed_tx": "signed_tx",
    "envelope_hash": "envelope_hash",
    "submitted_height": "submitted_height",
}


def _validate_update_args(
    status: BridgeDepositStatus | None, error_message: str | None, clear_fields: list[str] | None
) -> None:
    """Reject invalid update combinations before touching the DB."""
    if status == BridgeDepositStatus.WRITTEN_OFF and not error_message:
        raise ValueError("WRITTEN_OFF requires a written reason (error_message)")
    for f in clear_fields or []:
        if f not in _CLEARABLE_COLUMNS:
            raise ValueError(f"cannot clear unknown field {f!r}")


def _build_update_query(
    updates: list[str],
    expected_statuses: Collection[BridgeDepositStatus | str] | None,
    expected_owner: str | None = None,
) -> tuple[str, list[Any]] | None:
    """Assemble the UPDATE ... WHERE clause. Returns (query, extra_params)
    or None when there is nothing to update."""
    owner_clause = " AND owner = ?" if expected_owner is not None else ""
    owner_params = [expected_owner] if expected_owner is not None else []
    if expected_statuses:
        expected = tuple(s.value if isinstance(s, BridgeDepositStatus) else str(s) for s in expected_statuses)
        query = (
            f"UPDATE eth_deposits SET {', '.join(updates)} "  # nosec
            f"WHERE lower(tx_hash) IN (?, ?) AND status IN ({', '.join('?' for _ in expected)}){owner_clause}"
        )
        return query, list(expected) + owner_params
    if not updates:
        return None
    # every `updates` entry is a hardcoded "column = ?" literal above; values are bound via params
    # lower() + both spellings: legacy rows may hold a bare or mixed-case hash (#668)
    query = f"UPDATE eth_deposits SET {', '.join(updates)} WHERE lower(tx_hash) IN (?, ?){owner_clause}"  # nosec
    return query, owner_params


def update_deposit(
    eth_tx_hash: str,
    ait_amount: str | None = None,
    eth_usd_price: str | None = None,
    ait_usd_price: str | None = None,
    ait_tx_hash: str | None = None,
    status: BridgeDepositStatus | None = None,
    error_message: str | None = None,
    retry_count: int | None = None,
    next_retry_at: str | None = None,
    signed_tx: str | None = None,
    envelope_hash: str | None = None,
    submitted_height: int | None = None,
    rebroadcast_count: int | None = None,
    clear_fields: list[str] | None = None,
    expected_statuses: Collection[BridgeDepositStatus | str] | None = None,
    expected_owner: str | None = None,
) -> bool:
    """Update bridge deposit record.

    ``expected_statuses`` is the CAS predicate (#1839): when given, the
    UPDATE only lands while the row still sits in one of those statuses,
    so a stale writer cannot resurrect a row another writer already moved
    terminal (e.g. flip a written-off deposit back to SUBMITTED). rowcount
    0 -> False. Status values may be passed as the enum or its ``.value``.
    ``expected_owner`` (#3696) additionally pins the row's ``owner`` column
    so a gate decision taken on a just-created monitor row cannot land on a
    wallet-owned row that raced into the same tx hash.
    """
    if status is not None:
        # #1919: wallet-vocabulary states ('verified', 'rejected') are not
        # monitor writes — a stray string must fail loudly here, not land
        # a row no worklist owns. Coerce by value so a valid .value string
        # and a reloaded-generation member both normalize to the enum.
        status = _coerce_deposit_status(status)
    _validate_update_args(status, error_message, clear_fields)
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()

        updates = []
        params: list[Any] = []

        for f in clear_fields or []:
            updates.append(f"{_CLEARABLE_COLUMNS[f]} = NULL")

        for column, value in (
            ("amount_ait", ait_amount),
            ("eth_usd_price", eth_usd_price),
            ("ait_usd_price", ait_usd_price),
            ("ait_tx_hash", ait_tx_hash),
            ("envelope_hash", envelope_hash),
            ("signed_tx", signed_tx),
            ("submitted_height", submitted_height),
            ("rebroadcast_count", rebroadcast_count),
            ("error_message", error_message),
            ("retry_count", retry_count),
            ("next_retry_at", next_retry_at),
        ):
            if value is not None:
                updates.append(f"{column} = ?")
                params.append(value)
        if status is not None:
            updates.append("status = ?")
            params.append(status.value)

        if status is not None and status in (
            BridgeDepositStatus.COMPLETED,
            BridgeDepositStatus.FAILED,
            BridgeDepositStatus.WRITTEN_OFF,
        ):
            updates.append("completed_at = ?")
            params.append(datetime.now(UTC).isoformat())

        params.extend(_tx_hash_keys(eth_tx_hash))

        built = _build_update_query(updates, expected_statuses, expected_owner)
        if built is None:
            return False
        query, extra_params = built
        params.extend(extra_params)

        if updates:
            cursor.execute(query, params)
            conn.commit()
            return cursor.rowcount > 0

        return False


def get_deposit(eth_tx_hash: str) -> dict[str, Any] | None:
    """Get deposit by transaction hash — any spelling (issue #668: callers
    pass web3-bare or RPC ``0x`` forms; legacy rows may carry either)."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()

        # Deterministic pick when legacy case-variant duplicates exist
        # (#2823): bare fetchone returned an arbitrary row. The earliest
        # record is the original deposit row.
        cursor.execute(
            f"{_DEPOSIT_SELECT} WHERE lower(tx_hash) IN (?, ?) ORDER BY created_at ASC, id ASC",  # nosec
            _tx_hash_keys(eth_tx_hash),
        )
        row = cursor.fetchone()

        if row:
            return dict(row)
        return None


def get_deposits(status: BridgeDepositStatus | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Get deposits with optional status filter."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()

        if status:
            cursor.execute(
                f"{_DEPOSIT_SELECT} WHERE status = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (status.value, limit, offset),
            )
        else:
            cursor.execute(f"{_DEPOSIT_SELECT} ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

        rows = cursor.fetchall()

        return [dict(row) for row in rows]


def count_deposits(status: BridgeDepositStatus | None = None) -> int:
    """Count deposits with optional status filter."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()

        if status:
            cursor.execute("SELECT COUNT(*) FROM eth_deposits WHERE status = ?", (status.value,))
        else:
            cursor.execute("SELECT COUNT(*) FROM eth_deposits")

        count: int = cursor.fetchone()[0]

        return count


def count_pending_retry() -> int:
    """PENDING_RETRY rows including those whose next_retry_at is still ahead."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM eth_deposits WHERE status = ?",
            (BridgeDepositStatus.PENDING_RETRY.value,),
        )
        return int(cursor.fetchone()[0])


def get_deposits_for_retry(now_iso: str | None = None) -> list[dict[str, Any]]:
    """Get deposits in PENDING_RETRY status whose next_retry_at has passed."""
    if now_iso is None:
        now_iso = datetime.now(UTC).isoformat()
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"{_DEPOSIT_SELECT} WHERE status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at ASC",
            (BridgeDepositStatus.PENDING_RETRY.value, now_iso),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def sum_committed_ait(
    exclude_tx_hash: str | None = None,
    *,
    shared_mint_account: bool = False,
    row_position: tuple[str, str] | None = None,
    count_in_motion_only: bool = False,
) -> Decimal:
    """AIT still owed by every non-terminal row *against the payout account*.

    The committed set is aligned with actual payout-account exposure
    (#2829): ``processing``/``pending_retry``/``submitted`` are this
    monitor's own payout pipeline and always commit the payout wallet.
    ``pending``/``verified`` are wallet-side mint vocabulary — a lingering
    'pending' row belongs to the wallet watcher, not this monitor (every
    monitor exit path moves a row out of PENDING within the same pass),
    and 'verified' means the wallet's mint TRANSFER is in flight. Those
    rows debit the wallet's GENESIS mint account, which is the payout
    account only when the deployment shares the keys — the caller passes
    ``shared_mint_account`` for that case; otherwise they are foreign-
    account exposure and counting them overstates the committed float.

    ``exclude_tx_hash`` drops one row from the sum: the payout cap evaluates
    a deposit that is itself a non-terminal row, and counting its own
    amount_ait would double-subtract it (#2828).

    ``count_in_motion_only`` splits the two accountings #5062 requires.
    Committed exists to stop new payouts sizing against float already
    spoken for — but a ``pending_retry`` row carrying no signed envelope
    has NOTHING in motion: no nonce occupied, no wei spent, and its own
    execution re-validates against the real balance at retry time. Counting
    it reserves the float for a spend that may be impossible right now —
    one oversized manual row waiting for a top-up used to zero the
    available balance and starve every deposit behind it (#5062). With the
    flag set, envelope-less ``pending_retry`` rows do not count; a row
    carrying a signed envelope still does, always — that money may be in
    motion whatever the row status. Admission control (the cap gate, the
    manual coverage gate) passes the flag; the low-float ALERT does not —
    conservatism is correct for a warning signal even though it is wrong
    for admission control, and the two accountings must not unify.

    ``row_position`` is the ``(created_at, tx_hash)`` of the row being
    evaluated, for the retry-path FIFO rule (#5024): a ``pending_retry``
    row counts only when it *precedes* the evaluated row in the queue.
    The retry pass runs oldest-first, so a younger row's amount is not
    scarce float yet — it re-evaluates after the older one resolves, and
    counting it here used to fail the older row terminally on the strength
    of deposits that arrived after it. ``submitted``/``processing`` rows
    count regardless of position — a broadcast envelope is real exposure
    however young — and so do wallet-side rows, which the monitor's FIFO
    does not order. First-sight evaluation passes no position: everything
    in the queue precedes a row being born, so the sum is unchanged.
    """
    pipeline = [
        BridgeDepositStatus.PROCESSING.value,
        BridgeDepositStatus.PENDING_RETRY.value,
        BridgeDepositStatus.SUBMITTED.value,
    ]
    if shared_mint_account:
        # Wallet-side mint rows pay from the same account: 'pending' awaits
        # its mint, 'verified' has the TRANSFER in flight. 'minting' is the
        # in-between state #4407 added wallet-side — the mint is being
        # signed right now; missing it here un-counts a payout-account
        # debit in progress exactly while it is most exposed (#5030).
        pipeline += [BridgeDepositStatus.PENDING.value, "verified", "minting"]
        sql = "SELECT amount_ait, status, created_at, tx_hash, signed_tx FROM eth_deposits WHERE status IN (?, ?, ?, ?, ?, ?)"
    else:
        sql = "SELECT amount_ait, status, created_at, tx_hash, signed_tx FROM eth_deposits WHERE status IN (?, ?, ?)"
    params: list[object] = pipeline
    if exclude_tx_hash is not None:
        sql += " AND lower(tx_hash) NOT IN (?, ?)"
        params.extend(_tx_hash_keys(exclude_tx_hash))
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        total = Decimal(0)
        for amt, row_status, row_created, row_hash, row_signed in cursor.fetchall():
            if count_in_motion_only and row_status == BridgeDepositStatus.PENDING_RETRY.value and not row_signed:
                # #5062: nothing in motion — no envelope, no nonce. A spend
                # that cannot execute right now must not reserve the float
                # against rows that can.
                continue
            if (
                row_position is not None
                and row_status == BridgeDepositStatus.PENDING_RETRY.value
                and (str(row_created or ""), str(row_hash or "")) >= row_position
            ):
                # #5024: a queued row that is not strictly older than the
                # evaluated one is behind it in the FIFO line — not scarce
                # float yet. (The tuple compare covers same-timestamp ties
                # deterministically; the evaluated row itself is excluded
                # either way because it is not strictly older than itself.)
                continue
            try:
                total += Decimal(str(amt or "0"))
            except ArithmeticError:
                continue  # unparseable amount — count nothing rather than die
        return total


def get_submitted_deposits() -> list[dict[str, Any]]:
    """Get deposits whose payout was broadcast but not yet confirmed sealed.

    These rows own a signed payout envelope; the confirmation sweep checks
    them each poll — they are never re-signed.
    """
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"{_DEPOSIT_SELECT} WHERE status = ? ORDER BY created_at ASC",
            (BridgeDepositStatus.SUBMITTED.value,),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def get_stranded_deposits(cutoff_iso: str) -> list[dict[str, Any]]:
    """Non-terminal rows older than ``cutoff_iso`` that no worklist owns (#1919).

    The block scan never revisits old txs, the retry queue reads only
    ``pending_retry`` and the seal sweep only ``submitted`` — so a row
    left in ``pending``/``processing`` by a crash, flipped to a
    wallet-vocabulary state (``verified`` by the wallet admin route), or
    carrying an unrecognized status is invisible to every scan: funds
    received, payout owed or deliberately unresolved, and no alert.
    Terminal statuses and worklist-owned statuses are excluded — the
    latter have their own health alerts. Resolution is always an operator
    decision (write-off / manual-payout / wallet-side completion), never
    an automatic pay: a ``verified`` row's wallet-side TRANSFER may
    already have landed.
    """
    excluded = sorted(DEPOSIT_TERMINAL_STATUSES | DEPOSIT_WORKLIST_STATUSES)
    placeholders = ", ".join("?" for _ in excluded)
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            # excluded values are hardcoded literals bound as parameters;
            # identifiers come from the fixed _DEPOSIT_SELECT projection.
            f"{_DEPOSIT_SELECT} WHERE (created_at IS NULL OR created_at < ?) "
            f"AND status NOT IN ({placeholders}) ORDER BY created_at ASC",
            (cutoff_iso, *excluded),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def fail_stale_manual_pending(cutoff_iso: str) -> int:
    """Terminally fail stale ``manual-*`` rows stuck in PENDING (#1433).

    ``admin.py manual-payout`` mints synthetic rows (``manual-<ts>``) that
    only the admin command itself advances to SUBMITTED. A crash between
    ``create_deposit`` and the SUBMITTED write leaves a PENDING row no
    sweep owns: the retry queue reads only ``pending_retry`` and would
    reprice ``eth_amount='0'`` forever, and nothing else selects PENDING.
    Rows younger than ``cutoff_iso`` may be mid-command — only stale ones
    are failed. The ``manual-%`` prefix is the only safe selector: the
    wallet side shares this table and owns every other 'pending' row.
    """
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE eth_deposits
            SET status = ?, error_message = ?, completed_at = ?
            WHERE status = ? AND tx_hash LIKE 'manual-%' AND created_at < ?
            """,
            (
                BridgeDepositStatus.FAILED.value,
                "orphaned manual payout row — process died before submit; re-issue manual-payout",
                datetime.now(UTC).isoformat(),
                BridgeDepositStatus.PENDING.value,
                cutoff_iso,
            ),
        )
        conn.commit()
        return cursor.rowcount


def record_outbound(
    tx_hash: str,
    to_address: str,
    value_wei: int,
    block_height: int,
    kind: str,
    gas_wei: int | None = None,
    matched_deposit_tx: str | None = None,
    note: str | None = None,
) -> bool:
    """Ledger one outbound ETH leg sent from the bridge wallet (B13).

    ``kind`` is ``refund`` | ``withdrawal`` | ``unidentified``; ``value_eth``
    is stored as a decimal ETH string like ``eth_deposits.amount_eth``.
    INSERT OR IGNORE on the tx-hash PRIMARY KEY makes a re-scan of the same
    block harmless. Returns True when a row was written. The hash is
    stored canonicalized — a re-scan through a differently-spelled source
    must dedupe, not double-ledger (issue #668).
    """
    tx_hash = canon_tx_hash(tx_hash)
    if matched_deposit_tx is not None:
        matched_deposit_tx = canon_tx_hash(matched_deposit_tx)
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT OR IGNORE INTO bridge_outbound
            (tx_hash, to_address, value_eth, value_wei, gas_wei, block_height, kind, matched_deposit_tx, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tx_hash,
                to_address,
                str(Decimal(value_wei) / Decimal(10**18)),
                str(value_wei),
                gas_wei,
                block_height,
                kind,
                matched_deposit_tx,
                note,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0


def match_outbound_refund(to_address: str, value_wei: int) -> str | None:
    """Match a positive send against a terminal unpaid deposit, not a payout in flight.

    #5028 two-part correctness fix:

    - ``signed_tx`` must match the empty string as well as NULL: the
      abandon path clears the dead envelope to ``''``, so a deposit that
      failed *after abandoned payouts* — exactly the row an operator
      refunds — never matched and its refund booked ``unidentified``.
    - What ``bridge_outbound`` already records as refunded *for that
      deposit* is subtracted first: a send matches only up to the
      deposit's remaining unrefunded amount. A second full refund to the
      same depositor therefore no longer re-matches the same deposit —
      before this, a double refund looked like two proper refunds.
    """
    if value_wei <= 0 or not to_address:
        return None
    with closing(_db_connection()) as conn:
        rows = conn.execute(
            """
            SELECT tx_hash, amount_eth FROM eth_deposits
            WHERE lower(from_address) = ? AND status IN (?, ?)
              AND (ait_tx_hash IS NULL OR ait_tx_hash = '')
              AND (signed_tx IS NULL OR signed_tx = '')
            ORDER BY created_at DESC, tx_hash DESC
            """,
            (to_address.lower(), BridgeDepositStatus.FAILED, BridgeDepositStatus.WRITTEN_OFF),
        ).fetchall()
        for tx_hash, amount_eth in rows:
            canon_hash, bare_hash = _tx_hash_keys(tx_hash)
            refunded_wei = 0
            for (prior_wei,) in conn.execute(
                """
                SELECT value_wei FROM bridge_outbound
                WHERE kind = 'refund' AND lower(matched_deposit_tx) IN (?, ?)
                """,
                (canon_hash, bare_hash),
            ):
                if prior_wei:
                    try:
                        refunded_wei += int(prior_wei)
                    except (TypeError, ValueError):
                        continue  # unreadable leg — count nothing rather than die
            remaining_wei = _outbound_row_wei(None, amount_eth) - refunded_wei
            if value_wei <= remaining_wei:
                return canon_tx_hash(tx_hash)
    return None


# Fixed literals only — never user input — so the identifier interpolation
# in release_sources() below is safe and carries its nosec for B608.
_RELEASE_SOURCES = (
    ("eth_withdrawals", ""),
    ("bridge_sell_locks", "bridge_sell_locks release"),
    ("exchange_settlements", "exchange_settlements release"),
)


_HEX_CHARS = frozenset("0123456789abcdef")


def canon_tx_hash(value: str) -> str:
    """Canonical ``0x``-prefixed lowercase form for tx-hash joins.

    web3's ``tx.hash.hex()`` is unprefixed while the wallet side writes
    ``eth_tx_hash`` rows ``0x``-prefixed — joins between them must
    normalize both sides or release-leg sends fall through to
    ``unidentified`` (issue #652) and the two deposit writers produce
    distinct spellings of the same key, defeating the UNIQUE dedupe
    (issue #668). Non-hex synthetic ids (``manual-…`` payout rows) are
    not hashes and pass through unchanged.
    """
    s = str(value)
    body = s[2:] if s[:2].lower() == "0x" else s
    lowered = body.lower()
    if not lowered or any(c not in _HEX_CHARS for c in lowered):
        return s
    return "0x" + lowered


def _tx_hash_keys(value: str) -> tuple[str, str]:
    """Stored spellings a ``tx_hash`` lookup must cover: the canonical
    ``0x``-lower form plus the legacy unprefixed form written before the
    #668 storage-boundary normalization. Pair with ``lower(tx_hash)`` in
    the WHERE clause so mixed-case legacy rows also match."""
    canon = canon_tx_hash(value)
    bare = canon[2:] if canon.startswith("0x") else canon
    # The WHERE clause compares lower(tx_hash), so the bound parameters must
    # be lowercase as well — a mixed-case synthetic id like manual-…T…
    # otherwise matches its own row in INSERT but never in UPDATE/SELECT,
    # orphaning the payout envelope updates silently (rowcount is unchecked).
    return (canon.lower(), bare.lower())


def release_sources() -> dict[str, str]:
    """Lowercased ``eth_tx_hash`` -> source label for each release-leg table.

    Sell locks and exchange settlements drive payouts too; a send whose hash
    appears there is a ``withdrawal`` with the source named, not unidentified.
    Each table may be absent (the wallet side bootstraps them) — missing is
    just fewer rows, never an error.
    """
    out: dict[str, str] = {}
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        for table, label in _RELEASE_SOURCES:
            try:
                cursor.execute(f"SELECT eth_tx_hash FROM {table} WHERE eth_tx_hash IS NOT NULL")  # nosec
            except sqlite3.OperationalError:
                continue
            for (h,) in cursor.fetchall():
                out.setdefault(canon_tx_hash(h), label)
    return out


def reclassify_outbound_releases() -> int:
    """Upgrade provisional outbound rows when wallet-side release evidence arrives."""
    sources = release_sources()
    if not sources:
        return 0
    with closing(_db_connection()) as conn:
        candidates = conn.execute("SELECT tx_hash FROM bridge_outbound WHERE kind IN ('refund', 'unidentified')").fetchall()
        updates = []
        for (tx_hash,) in candidates:
            source = sources.get(canon_tx_hash(tx_hash))
            if source is not None:
                updates.append((source, source, source, tx_hash))
        result = conn.executemany(
            """
            UPDATE bridge_outbound
            SET kind = 'withdrawal', matched_deposit_tx = NULL,
                note = CASE WHEN ? = '' THEN note
                            WHEN COALESCE(note, '') = '' THEN ?
                            ELSE note || '; ' || ? END
            WHERE tx_hash = ? AND kind IN ('refund', 'unidentified')
            """,
            updates,
        )
        conn.commit()
        return result.rowcount


def release_tx_hashes() -> set[str]:
    """Lowercased ``eth_tx_hash`` values across all release-leg tables
    (``eth_withdrawals``, ``bridge_sell_locks``, ``exchange_settlements``).
    Empty where the wallet side has not bootstrapped a table yet.
    """
    return set(release_sources())


def _outbound_row_wei(value_wei: object, value_eth: object) -> int:
    """Exact wei for one bridge_outbound leg. ``value_wei`` is authoritative;
    pre-column rows fall back to the decimal text (value_eth's NUMERIC
    affinity already rounded it to REAL at insert — best available)."""
    if value_wei is not None:
        return int(value_wei)
    return int((Decimal(str(value_eth or 0)) * Decimal(10**18)).to_integral_value(rounding=ROUND_DOWN))


def outbound_totals_wei() -> dict[str, int]:
    """Ledger-derived outbound terms for the reconcile (design section 5)."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(bridge_outbound)")
        columns = {row[1] for row in cursor.fetchall()}
        if not columns:
            return {"refund": 0, "withdrawal": 0, "unidentified": 0, "gas_wei": 0}
        # No CAST AS REAL / SUM in SQL: value_eth is REAL-affinity and a
        # float64 sum loses wei-level precision (#2927). Rows are summed as
        # exact integer wei in Python instead.
        if "value_wei" in columns:
            cursor.execute("SELECT kind, value_eth, value_wei, gas_wei FROM bridge_outbound")
        else:
            cursor.execute("SELECT kind, value_eth, NULL, gas_wei FROM bridge_outbound")
        terms: dict[str, int] = {"refund": 0, "withdrawal": 0, "unidentified": 0}
        gas_total = 0
        for kind, value_eth, value_wei, gas_wei in cursor.fetchall():
            kind = str(kind)
            # self_send rows return their value to the same wallet — only
            # their gas is outbound. Unknown kinds still count (a hand-written
            # kind must not be silently dropped from the books).
            if kind != "self_send":
                terms[kind] = terms.get(kind, 0) + _outbound_row_wei(value_wei, value_eth)
            gas_total += int(gas_wei or 0)
        terms["gas_wei"] = gas_total
        return terms


def get_cursor(key: str = "last_processed_block") -> int | None:
    """Get the persisted block cursor."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM bridge_cursor WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row[0] if row else None


def set_cursor(key: str, value: int) -> None:
    """Set the persisted block cursor."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO bridge_cursor (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
            (key, value, value),
        )
        conn.commit()


def get_monitor_state(key: str) -> str | None:
    """Read a ``bridge_monitor_state`` value — the shared key/value channel
    the wallet side also uses (same DDL, either service may bootstrap)."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM bridge_monitor_state WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row[0] if row else None


def set_monitor_state(key: str, value: str) -> None:
    """Write a ``bridge_monitor_state`` value."""
    with closing(_db_connection()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO bridge_monitor_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
