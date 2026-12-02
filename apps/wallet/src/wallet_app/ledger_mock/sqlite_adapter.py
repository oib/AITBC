from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


# #3308: wallet_events gets a row per recorded event and was never pruned —
# cap it so the table cannot grow without bound. Keeps the newest N rows.
_EVENTS_MAX_ROWS = int(os.getenv("WALLET_EVENTS_MAX_ROWS", "100000"))


@dataclass
class WalletRecord:
    wallet_id: str
    public_key: str
    metadata: dict[str, Any]


@dataclass
class WalletEvent:
    wallet_id: str
    event_type: str
    payload: dict[str, Any]


class SQLiteLedgerAdapter:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        # MEM-SQLITE-PRAGMA-RESIDUAL-1 (#3909): WAL + busy_timeout parity with
        # the #3869 recipe — the ledger mock shares files with live writers.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wallets (
                    wallet_id TEXT PRIMARY KEY,
                    public_key TEXT NOT NULL,
                    metadata TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS wallet_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wallet_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(wallet_id) REFERENCES wallets(wallet_id)
                )
                """
            )
        # #3292: wallet_ledger.db was created 0644 (unit umask 022) on a
        # traversable /var/lib/aitbc — restrict to owner-only like
        # keystore.db (persistent_service.py).
        try:
            os.chmod(self._db_path, 0o600)
        except OSError as exc:
            logger.warning("Could not restrict ledger permissions on %s: %s", self._db_path, exc)

    def upsert_wallet(self, wallet_id: str, public_key: str, metadata: dict[str, Any]) -> None:
        payload = json.dumps(metadata)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO wallets(wallet_id, public_key, metadata)
                VALUES (?, ?, ?)
                ON CONFLICT(wallet_id) DO UPDATE SET public_key=excluded.public_key, metadata=excluded.metadata
                """,
                (wallet_id, public_key, payload),
            )

    def get_wallet(self, wallet_id: str) -> WalletRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT wallet_id, public_key, metadata FROM wallets WHERE wallet_id = ?",
                (wallet_id,),
            ).fetchone()
        if row is None:
            return None
        return WalletRecord(wallet_id=row["wallet_id"], public_key=row["public_key"], metadata=json.loads(row["metadata"]))

    def list_wallets(self) -> Iterable[WalletRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT wallet_id, public_key, metadata FROM wallets").fetchall()
        for row in rows:
            yield WalletRecord(wallet_id=row["wallet_id"], public_key=row["public_key"], metadata=json.loads(row["metadata"]))

    def record_event(self, wallet_id: str, event_type: str, payload: dict[str, Any]) -> None:
        data = json.dumps(payload)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO wallet_events(wallet_id, event_type, payload) VALUES (?, ?, ?)",
                (wallet_id, event_type, data),
            )
            # Retention: id is AUTOINCREMENT/monotonic — id <= max(id) - cap
            # keeps the newest _EVENTS_MAX_ROWS rows (no-op below the cap).
            conn.execute(
                "DELETE FROM wallet_events WHERE id <= (SELECT MAX(id) - ? FROM wallet_events)",
                (_EVENTS_MAX_ROWS,),
            )

    def list_events(self, wallet_id: str) -> Iterable[WalletEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT wallet_id, event_type, payload FROM wallet_events WHERE wallet_id = ? ORDER BY id",
                (wallet_id,),
            ).fetchall()
        for row in rows:
            yield WalletEvent(
                wallet_id=row["wallet_id"],
                event_type=row["event_type"],
                payload=json.loads(row["payload"]),
            )
