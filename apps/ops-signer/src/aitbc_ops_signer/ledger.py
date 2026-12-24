"""Rolling 24h spend counter in sqlite.

The day cap is the only stateful policy bound and it must be atomic:
two concurrent requests must not both read headroom and both pass.
BEGIN IMMEDIATE takes the write lock before the sum is read, so the
check-and-admit is a single critical section on the db file.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

WINDOW_SECONDS = 86_400
# Rows are kept well past the cap window so the (memo, to, amount) dedupe
# can still recognize a retry of an ambiguous send, and so an operator can
# reconcile a hashless row. Without pruning the table — and the per-request
# SUM scan — grows forever (#2827).
RETENTION_SECONDS = 7 * WINDOW_SECONDS
# Bound on the BEGIN IMMEDIATE wait (#3499): each attempt gets a short
# busy timeout and the whole acquisition a hard deadline, so a wedged
# writer stalls admits for seconds — not the ~33 min the old
# 200 x 10 s retry loop could reach.
BEGIN_LOCK_BUDGET_SECONDS = 10
_BEGIN_ATTEMPT_BUSY_MS = 200


class DailyLedger:
    def __init__(self, path: str | Path, *, begin_timeout: float = BEGIN_LOCK_BUDGET_SECONDS) -> None:
        self._path = str(path)
        self._begin_timeout = begin_timeout
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS spends ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts REAL NOT NULL, "
                "amount_units INTEGER NOT NULL, "
                "memo TEXT NOT NULL, "
                "to_addr TEXT NOT NULL, "
                "tx_hash TEXT)"
            )
        # The cap/dedupe ledger is root-only state (#3496): 0600
        # regardless of the caller's umask (the unit also sets
        # UMask=0077; this covers non-systemd runs).
        os.chmod(self._path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # isolation_level=None -> autocommit: every statement commits unless
            # inside an explicit BEGIN, so record_tx_hash/release cannot leave an
            # open write transaction holding the lock (that deadlocked admit).
            conn = sqlite3.connect(self._path, timeout=10, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=10000")
            # MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): WAL + synchronous=NORMAL —
            # busy_timeout was already tuned for the admit-lock protocol;
            # the journal mode was still the rollback default.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def _begin_immediate(self, conn: sqlite3.Connection) -> None:
        """BEGIN IMMEDIATE can return SQLITE_BUSY at once on a deferred-to-
        immediate upgrade (the busy timeout does not cover that case), so
        retry the lock acquisition briefly — but bounded: each attempt
        waits at most _BEGIN_ATTEMPT_BUSY_MS and the whole acquisition
        gives up after self._begin_timeout (~10 s), matching the docstring
        contract instead of 200 x the 10 s connection busy timeout (#3499).
        """
        conn.execute(f"PRAGMA busy_timeout={_BEGIN_ATTEMPT_BUSY_MS}")
        deadline = time.monotonic() + self._begin_timeout
        try:
            while True:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    return
                except sqlite3.OperationalError as e:
                    if "locked" not in str(e):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("ledger lock unavailable") from e
                    time.sleep(0.05)
        finally:
            conn.execute("PRAGMA busy_timeout=10000")

    def spent_last_24h(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        row = (
            self._connect()
            .execute(
                "SELECT COALESCE(SUM(amount_units),0) FROM spends WHERE ts > ?",
                (now - WINDOW_SECONDS,),
            )
            .fetchone()
        )
        return int(row[0])

    @staticmethod
    def _admit_core(
        conn: sqlite3.Connection,
        amount_units: int,
        *,
        memo: str,
        to_addr: str,
        max_per_day: int,
        now: float,
        dedupe: bool,
    ) -> tuple[str, int | None, str | None]:
        """Prune, optionally dedupe, cap-check and insert — inside the
        caller's open IMMEDIATE transaction. Returns
        ``(kind, row_id, tx_hash)``: ``admitted`` / ``replay`` /
        ``in_flight`` / ``over_cap``."""
        # Hashless rows (send outcome unknown) are never auto-pruned:
        # they are ambiguous sends awaiting operator reconciliation,
        # and dropping one would let an identical retry double-pay
        # (AUDIT-OPSSIGN-HASHLESS-RETRY-ADMITTED-AFTER-24H-1, #3491).
        conn.execute("DELETE FROM spends WHERE ts < ? AND tx_hash IS NOT NULL", (now - RETENTION_SECONDS,))
        if dedupe:
            # An identical (memo, to, amount) request matching ANY
            # retained row is a retry of the same payment, not a new
            # one — regardless of age. The retention prune above is
            # the only bound: a hashless row older than the 24h cap
            # window still blocks a blind resubmit, which is exactly
            # the ambiguous-send case this dedupe exists for. Replay
            # the recorded hash, or refuse while the earlier send's
            # outcome is still unknown (#2827, #3491).
            row = conn.execute(
                "SELECT id, tx_hash FROM spends WHERE memo = ? AND to_addr = ? AND amount_units = ? ORDER BY id DESC LIMIT 1",
                (memo, to_addr, amount_units),
            ).fetchone()
            if row is not None:
                return ("replay" if row[1] else "in_flight", int(row[0]), row[1])
        spent = conn.execute(
            "SELECT COALESCE(SUM(amount_units),0) FROM spends WHERE ts > ?",
            (now - WINDOW_SECONDS,),
        ).fetchone()[0]
        if int(spent) + amount_units > max_per_day:
            return ("over_cap", None, None)
        cur = conn.execute(
            "INSERT INTO spends(ts,amount_units,memo,to_addr) VALUES (?,?,?,?)",
            (now, amount_units, memo, to_addr),
        )
        return ("admitted", int(cur.lastrowid or 0), None)

    def admit(self, amount_units: int, *, memo: str, to_addr: str, max_per_day: int) -> int | None:
        """Record a spend iff the rolling-day total stays within the cap.

        Returns the new row id, or None when the cap would be exceeded.
        BEGIN IMMEDIATE serializes concurrent callers: the second sees the
        first's already-committed sum.
        """
        conn = self._connect()
        now = time.time()
        try:
            self._begin_immediate(conn)
            kind, row_id, _ = self._admit_core(
                conn, amount_units, memo=memo, to_addr=to_addr, max_per_day=max_per_day, now=now, dedupe=False
            )
            if kind == "over_cap":
                conn.execute("ROLLBACK")
                return None
            conn.execute("COMMIT")
            return row_id
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def admit_or_find(
        self, amount_units: int, *, memo: str, to_addr: str, max_per_day: int
    ) -> tuple[str, int | None, str | None]:
        """Atomic admit-or-dedupe for the sign path (#2827).

        Returns ``(kind, row_id, tx_hash)`` — ``admitted`` (new spend row,
        proceed to sign), ``replay`` (identical payment already sent;
        ``tx_hash`` is its recorded hash), ``in_flight`` (identical
        payment admitted but its send outcome is still unknown — do NOT
        resubmit), or ``over_cap``.
        """
        conn = self._connect()
        now = time.time()
        try:
            self._begin_immediate(conn)
            kind, row_id, tx_hash = self._admit_core(
                conn, amount_units, memo=memo, to_addr=to_addr, max_per_day=max_per_day, now=now, dedupe=True
            )
            conn.execute("COMMIT")
            return kind, row_id, tx_hash
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def lookup_duplicate(self, *, memo: str, to_addr: str, amount_units: int) -> tuple[str, str | None]:
        """Read-only dedupe probe for ``dry_run`` (#3500).

        Returns ``("none" | "replay" | "in_flight", tx_hash)`` for the most
        recent retained row matching ``(memo, to_addr, amount_units)`` —
        the same match ``admit_or_find`` would make, minus the insert and
        the cap check. A hashed row past ``RETENTION_SECONDS`` would have
        been pruned by the real admit path, so it does not count here;
        hashless rows are never pruned and always count.
        """
        now = time.time()
        row = (
            self._connect()
            .execute(
                "SELECT tx_hash FROM spends WHERE memo = ? AND to_addr = ? AND amount_units = ? "
                "AND (tx_hash IS NULL OR ts > ?) ORDER BY id DESC LIMIT 1",
                (memo, to_addr, amount_units, now - RETENTION_SECONDS),
            )
            .fetchone()
        )
        if row is None:
            return ("none", None)
        return ("replay" if row[0] else "in_flight", row[0])

    def record_tx_hash(self, row_id: int, tx_hash: str) -> None:
        self._connect().execute("UPDATE spends SET tx_hash=? WHERE id=?", (tx_hash, row_id))

    def release(self, row_id: int) -> None:
        """Remove an admitted-but-never-sent row so a failed send does not burn headroom."""
        self._connect().execute("DELETE FROM spends WHERE id=?", (row_id,))

    def unreconciled(self) -> list[dict]:
        """Hashless spend rows — sends whose outcome was never recorded.

        These outlive the retention prune until an operator fills the
        hash (``reconcile``) or clears the row (``release``). Operators
        use this list to find them; the socket protocol deliberately
        exposes no client-callable reconcile (a caller that could clear
        a hashless row could also erase the dedupe that stops a
        double-pay).
        """
        rows = (
            self._connect()
            .execute("SELECT id, ts, amount_units, memo, to_addr FROM spends WHERE tx_hash IS NULL ORDER BY id")
            .fetchall()
        )
        return [{"id": int(r[0]), "ts": r[1], "amount_units": int(r[2]), "memo": r[3], "to_addr": r[4]} for r in rows]

    def hashed_spends(self) -> list[dict]:
        """Spend rows carrying a recorded tx_hash, oldest first (#5108).

        Read-only: the operator dead-hash check probes these against the
        chain — a hash proves pool admission, not payment, and a dropped
        transaction otherwise leaves no trace anywhere."""
        rows = (
            self._connect()
            .execute("SELECT id, ts, amount_units, memo, to_addr, tx_hash FROM spends WHERE tx_hash IS NOT NULL ORDER BY id")
            .fetchall()
        )
        return [
            {"id": int(r[0]), "ts": r[1], "amount_units": int(r[2]), "memo": r[3], "to_addr": r[4], "tx_hash": r[5]}
            for r in rows
        ]

    def reconcile(self, row_id: int, tx_hash: str) -> bool:
        """Fill a hashless row's tx_hash. Returns False when the row is
        missing or already carries a hash — a recorded hash is never
        overwritten, so a typo cannot falsify the audit trail."""
        cur = self._connect().execute("UPDATE spends SET tx_hash=? WHERE id=? AND tx_hash IS NULL", (tx_hash, row_id))
        return cur.rowcount == 1
