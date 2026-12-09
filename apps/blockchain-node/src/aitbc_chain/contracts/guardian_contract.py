"""
AITBC Guardian Contract - Spending Limit Protection for Agent Wallets

This contract implements a spending limit guardian that protects autonomous agent
wallets from unlimited spending in case of compromise. It provides:
- Per-transaction spending limits
- Per-period (daily/hourly) spending caps
- Time-lock for large withdrawals
- Emergency pause functionality
- Multi-signature recovery for critical operations
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


def _keccak(data: bytes) -> bytes:
    """Lazy ``eth_utils.keccak`` — keeps eth_utils/eth_hash out of the import
    graph (#3851); only hashing paths pay for it."""
    from eth_utils import keccak

    return keccak(data)


def _to_checksum_address(address: str) -> str:
    """Lazy ``eth_utils.to_checksum_address`` (#3851)."""
    from eth_utils import to_checksum_address

    return to_checksum_address(address)


@contextmanager
def _tx(db_path):
    """Transaction context that actually closes. #4519: ``with
    sqlite3.connect(...) as conn`` is a *transaction* context — commit or
    rollback on exit — but never closes the connection, and in a long-lived
    blockchain-node process the unclosed objects pin db/wal/shm fds until
    the cyclic GC happens to reap them (same defect class as #4515).
    ``with conn:`` inside preserves the exact commit/rollback semantics the
    bare form had; the close is what the bare form never did."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@dataclass
class SpendingLimit:
    """Spending limit configuration"""

    per_transaction: int  # Maximum per transaction
    per_hour: int  # Maximum per hour
    per_day: int  # Maximum per day
    per_week: int  # Maximum per week


@dataclass
class TimeLockConfig:
    """Time lock configuration for large withdrawals"""

    threshold: int  # Amount that triggers time lock
    delay_hours: int  # Delay period in hours
    max_delay_hours: int  # Maximum delay period


@dataclass
class GuardianConfig:
    """Complete guardian configuration"""

    limits: SpendingLimit
    time_lock: TimeLockConfig
    guardians: list[str]  # Guardian addresses for recovery
    pause_enabled: bool = True
    emergency_mode: bool = False


class GuardianContract:
    """
    Guardian contract implementation for agent wallet protection
    """

    # #3911: spending_history was loaded wholesale and appended forever —
    # unbounded RAM per contract. get_operation_history returns the newest
    # records, so retaining the newest MAX records preserves that behavior
    # while bounding memory. ISO-8601 UTC timestamps sort lexically.
    # #4206: this cap bounds only the record list — the period-limit checks
    # read period_spend running totals, so evicted rows can never
    # undercount an in-window spend.
    MAX_SPENDING_HISTORY_RECORDS = 5000

    def __init__(self, agent_address: str, config: GuardianConfig, storage_path: str | None = None):
        self.agent_address = _to_checksum_address(agent_address)
        self.config = config

        # CRITICAL SECURITY FIX: Use persistent storage instead of in-memory
        if storage_path is None:
            storage_path = os.path.join(os.path.expanduser("~"), ".aitbc", "guardian_contracts")

        self.storage_dir = Path(storage_path)
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        # Database file for this contract
        self.db_path = self.storage_dir / f"guardian_{self.agent_address}.db"

        # Initialize persistent storage
        self._init_storage()

        # In-memory cache for performance (synced with storage). The
        # defaults must be assigned BEFORE _load_state(): it overlays the
        # persisted nonce/paused/emergency_mode on top of them — assigning
        # them after the load used to silently reset a paused,
        # emergency-locked contract back to live with nonce 0 (#4205).
        self.spending_history: list[dict[str, Any]] = []
        self.pending_operations: dict[str, dict[str, Any]] = {}
        self.paused = False
        self.emergency_mode = False

        # Contract state — _load_state() replaces the defaults above with
        # the persisted values when a contract_state row exists.
        self.nonce = 0
        self.guardian_approvals: dict[str, bool] = {}
        self._load_state()

        # Load data from persistent storage
        self._load_spending_history()
        # #4228: period_spend only accumulated spends executed after #4206 —
        # completed history rows recorded before then never contributed.
        self._backfill_period_spend()
        self._load_pending_operations()

    def _init_storage(self) -> None:
        """Initialize SQLite database for persistent storage"""
        with _tx(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS spending_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation_id TEXT UNIQUE,
                    agent_address TEXT,
                    to_address TEXT,
                    amount INTEGER,
                    data TEXT,
                    timestamp TEXT,
                    executed_at TEXT,
                    status TEXT,
                    nonce INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_operations (
                    operation_id TEXT PRIMARY KEY,
                    agent_address TEXT,
                    operation_data TEXT,
                    status TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_state (
                    agent_address TEXT PRIMARY KEY,
                    nonce INTEGER DEFAULT 0,
                    paused BOOLEAN DEFAULT 0,
                    emergency_mode BOOLEAN DEFAULT 0,
                    last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # #4206: running per-period spend totals. The hour/day/week
            # limit checks read these instead of scanning spending_history,
            # so the MAX_SPENDING_HISTORY_RECORDS cap on the record list
            # can never undercount an in-window spend.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS period_spend (
                    period_type TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    total INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (period_type, period_key)
                )
            """)

            conn.commit()

    def _load_state(self) -> None:
        """Load contract state from persistent storage"""
        with _tx(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT nonce, paused, emergency_mode FROM contract_state WHERE agent_address = ?", (self.agent_address,)
            )
            row = cursor.fetchone()

            if row:
                # sqlite BOOLEAN columns come back as 0/1 ints — normalize
                # so paused/emergency_mode stay real bools like the defaults.
                self.nonce = int(row[0])
                self.paused = bool(row[1])
                self.emergency_mode = bool(row[2])
            else:
                # Initialize state for new contract
                conn.execute(
                    "INSERT INTO contract_state (agent_address, nonce, paused, emergency_mode) VALUES (?, ?, ?, ?)",
                    (self.agent_address, 0, False, False),
                )
                conn.commit()

    def _save_state(self) -> None:
        """Save contract state to persistent storage"""
        with _tx(self.db_path) as conn:
            conn.execute(
                "UPDATE contract_state SET nonce = ?, paused = ?, emergency_mode = ?, last_updated = CURRENT_TIMESTAMP WHERE agent_address = ?",
                (self.nonce, self.paused, self.emergency_mode, self.agent_address),
            )
            conn.commit()

    def _load_spending_history(self) -> None:
        """Load spending history from persistent storage"""
        with _tx(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT operation_id, to_address, amount, data, timestamp, executed_at, status, nonce FROM spending_history WHERE agent_address = ? ORDER BY timestamp DESC LIMIT ?",
                (self.agent_address, self.MAX_SPENDING_HISTORY_RECORDS),
            )

            self.spending_history = []
            for row in cursor:
                self.spending_history.append(
                    {
                        "operation_id": row[0],
                        "to": row[1],
                        "amount": row[2],
                        "data": row[3],
                        "timestamp": row[4],
                        "executed_at": row[5],
                        "status": row[6],
                        "nonce": row[7],
                    }
                )

    def _save_spending_record(self, record: dict[str, Any]) -> None:
        """Save spending record to persistent storage"""
        with _tx(self.db_path) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO spending_history
                   (operation_id, agent_address, to_address, amount, data, timestamp, executed_at, status, nonce)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["operation_id"],
                    self.agent_address,
                    record["to"],
                    record["amount"],
                    record.get("data", ""),
                    record["timestamp"],
                    record.get("executed_at", ""),
                    record["status"],
                    record["nonce"],
                ),
            )
            conn.commit()

    def _enforce_spending_history_cap(self) -> None:
        """Keep only the newest MAX_SPENDING_HISTORY_RECORDS in memory (#3911).

        Evicts oldest-first by timestamp; the spending-limit windows (hour/
        day/week) and get_operation_history only ever read recent records,
        so dropping the tail cannot change any check outcome.
        """
        overflow = len(self.spending_history) - self.MAX_SPENDING_HISTORY_RECORDS
        if overflow <= 0:
            return
        self.spending_history.sort(key=lambda r: r["timestamp"])
        del self.spending_history[:overflow]

    def _load_pending_operations(self) -> None:
        """Load pending operations from persistent storage"""
        with _tx(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT operation_id, operation_data, status FROM pending_operations WHERE agent_address = ?",
                (self.agent_address,),
            )

            self.pending_operations = {}
            for row in cursor:
                operation_data = json.loads(row[1])
                operation_data["status"] = row[2]
                self.pending_operations[row[0]] = operation_data

    def _save_pending_operation(self, operation_id: str, operation: dict[str, Any]) -> None:
        """Save pending operation to persistent storage"""
        with _tx(self.db_path) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO pending_operations
                   (operation_id, agent_address, operation_data, status, updated_at)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (operation_id, self.agent_address, json.dumps(operation), operation["status"]),
            )
            conn.commit()

    def _remove_pending_operation(self, operation_id: str) -> None:
        """Remove pending operation from persistent storage"""
        with _tx(self.db_path) as conn:
            conn.execute(
                "DELETE FROM pending_operations WHERE operation_id = ? AND agent_address = ?",
                (operation_id, self.agent_address),
            )
            conn.commit()

    def _get_period_key(self, timestamp: datetime, period: str) -> str:
        """Generate period key for spending tracking"""
        if period == "hour":
            return timestamp.strftime("%Y-%m-%d-%H")
        elif period == "day":
            return timestamp.strftime("%Y-%m-%d")
        elif period == "week":
            # Get week number (Monday as first day)
            week_num = timestamp.isocalendar()[1]
            return f"{timestamp.year}-W{week_num:02d}"
        else:
            raise ValueError(f"Invalid period: {period}")

    def _record_period_spend(self, amount: int, timestamp: datetime) -> None:
        """Add a completed spend to the running hour/day/week totals (#4206).

        Called once per executed (completed) transaction — the same set of
        records the old history scan filtered on ``status == "completed"``.
        """
        with _tx(self.db_path) as conn:
            for period in ("hour", "day", "week"):
                conn.execute(
                    "INSERT INTO period_spend (period_type, period_key, total) VALUES (?, ?, ?) "
                    "ON CONFLICT(period_type, period_key) DO UPDATE SET total = total + excluded.total",
                    (period, self._get_period_key(timestamp, period), amount),
                )
            conn.commit()

    def _get_spent_in_period(self, period: str, timestamp: datetime | None = None) -> int:
        """Total completed spend in the period containing ``timestamp``.

        Reads the running totals written at execute time — exact no matter
        how many raw ``spending_history`` records the #3911 cap has evicted
        (#4206)."""
        if timestamp is None:
            timestamp = datetime.now(UTC)

        period_key = self._get_period_key(timestamp, period)
        with _tx(self.db_path) as conn:
            row = conn.execute(
                "SELECT total FROM period_spend WHERE period_type = ? AND period_key = ?",
                (period, period_key),
            ).fetchone()
        return int(row[0]) if row else 0

    def _backfill_period_spend(self) -> None:
        """#4228: reconcile ``period_spend`` upward from retained history.

        ``_record_period_spend`` only writes totals for transactions executed
        after #4206 — completed ``spending_history`` rows recorded before the
        upgrade never populated the running totals, so the hour/day/week
        checks undercounted in-window spend until those rows aged out.

        For every period, the sum of retained completed-history rows is a
        lower bound on true spend: post-#4206 rows live in BOTH totals, so
        ``MAX(existing, history_sum)`` lifts only the missing pre-upgrade
        amount and can never double-count. The upsert is idempotent — a
        second load computes the same bound and changes nothing — and a
        period whose post-upgrade rows were evicted from history keeps its
        larger ``period_spend`` total untouched. Rows evicted before this
        ran are unrecoverable, but eviction is oldest-first so they are
        necessarily outside the limit windows.
        """
        sums: dict[tuple[str, str], int] = {}
        for record in self.spending_history:
            if record.get("status") != "completed":
                continue
            try:
                timestamp = datetime.fromisoformat(record["timestamp"])
            except (TypeError, ValueError):
                continue
            for period in ("hour", "day", "week"):
                key = (period, self._get_period_key(timestamp, period))
                sums[key] = sums.get(key, 0) + int(record["amount"])
        if not sums:
            return
        with _tx(self.db_path) as conn:
            for (period, period_key), total in sums.items():
                conn.execute(
                    "INSERT INTO period_spend (period_type, period_key, total) VALUES (?, ?, ?) "
                    "ON CONFLICT(period_type, period_key) DO UPDATE SET total = MAX(period_spend.total, excluded.total)",
                    (period, period_key, total),
                )
            conn.commit()

    def _check_spending_limits(self, amount: int, timestamp: datetime | None = None) -> tuple[bool, str]:
        """Check if amount exceeds spending limits"""
        if timestamp is None:
            timestamp = datetime.now(UTC)

        # Check per-transaction limit
        if amount > self.config.limits.per_transaction:
            return False, f"Amount {amount} exceeds per-transaction limit {self.config.limits.per_transaction}"

        # Check per-hour limit
        spent_hour = self._get_spent_in_period("hour", timestamp)
        if spent_hour + amount > self.config.limits.per_hour:
            return False, f"Hourly spending {spent_hour + amount} would exceed limit {self.config.limits.per_hour}"

        # Check per-day limit
        spent_day = self._get_spent_in_period("day", timestamp)
        if spent_day + amount > self.config.limits.per_day:
            return False, f"Daily spending {spent_day + amount} would exceed limit {self.config.limits.per_day}"

        # Check per-week limit
        spent_week = self._get_spent_in_period("week", timestamp)
        if spent_week + amount > self.config.limits.per_week:
            return False, f"Weekly spending {spent_week + amount} would exceed limit {self.config.limits.per_week}"

        return True, "Spending limits check passed"

    def _requires_time_lock(self, amount: int) -> bool:
        """Check if amount requires time lock"""
        return amount >= self.config.time_lock.threshold

    def _create_operation_hash(self, operation: dict[str, Any]) -> str:
        """Create hash for operation identification"""
        operation_str = json.dumps(operation, sort_keys=True)
        return _keccak(operation_str.encode()).hex()

    def initiate_transaction(self, to_address: str, amount: int, data: str = "") -> dict[str, Any]:
        """
        Initiate a transaction with guardian protection

        Args:
            to_address: Recipient address
            amount: Amount to transfer
            data: Transaction data (optional)

        Returns:
            Operation result with status and details
        """
        # Check if paused
        if self.paused:
            return {"status": "rejected", "reason": "Guardian contract is paused", "operation_id": None}

        # Check emergency mode
        if self.emergency_mode:
            return {"status": "rejected", "reason": "Emergency mode activated", "operation_id": None}

        # Validate address
        try:
            to_address = _to_checksum_address(to_address)
        # any decode failure means invalid address
        except Exception:  # noqa: BLE001
            return {"status": "rejected", "reason": "Invalid recipient address", "operation_id": None}

        # Check spending limits
        limits_ok, limits_reason = self._check_spending_limits(amount)
        if not limits_ok:
            return {"status": "rejected", "reason": limits_reason, "operation_id": None}

        # Create operation
        operation = {
            "type": "transaction",
            "to": to_address,
            "amount": amount,
            "data": data,
            "timestamp": datetime.now(UTC).isoformat(),
            "nonce": self.nonce,
            "status": "pending",
        }

        operation_id = self._create_operation_hash(operation)
        operation["operation_id"] = operation_id

        # Check if time lock is required
        if self._requires_time_lock(amount):
            unlock_time = datetime.now(UTC) + timedelta(hours=self.config.time_lock.delay_hours)
            operation["unlock_time"] = unlock_time.isoformat()
            operation["status"] = "time_locked"

            # Store for later execution
            self.pending_operations[operation_id] = operation

            return {
                "status": "time_locked",
                "operation_id": operation_id,
                "unlock_time": unlock_time.isoformat(),
                "delay_hours": self.config.time_lock.delay_hours,
                "message": f"Transaction requires {self.config.time_lock.delay_hours}h time lock",
            }

        # Immediate execution for smaller amounts
        self.pending_operations[operation_id] = operation

        return {"status": "approved", "operation_id": operation_id, "message": "Transaction approved for execution"}

    def execute_transaction(self, operation_id: str, signature: str) -> dict[str, Any]:
        """
        Execute a previously approved transaction

        Args:
            operation_id: Operation ID from initiate_transaction
            signature: Transaction signature from agent

        Returns:
            Execution result
        """
        if operation_id not in self.pending_operations:
            return {"status": "error", "reason": "Operation not found"}

        operation = self.pending_operations[operation_id]

        # Check if operation is time locked
        if operation["status"] == "time_locked":
            unlock_time = datetime.fromisoformat(operation["unlock_time"])
            if datetime.now(UTC) < unlock_time:
                return {"status": "error", "reason": f"Operation locked until {unlock_time.isoformat()}"}

            operation["status"] = "ready"

        # Verify signature (simplified - in production, use proper verification)
        try:
            # In production, verify the signature matches the agent address
            # For now, we'll assume signature is valid
            pass
        # signature boundary reports failure to caller
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "reason": f"Invalid signature: {str(e)}"}

        # Record the transaction
        record = {
            "operation_id": operation_id,
            "to": operation["to"],
            "amount": operation["amount"],
            "data": operation.get("data", ""),
            "timestamp": operation["timestamp"],
            "executed_at": datetime.now(UTC).isoformat(),
            "status": "completed",
            "nonce": operation["nonce"],
        }

        # CRITICAL SECURITY FIX: Save to persistent storage
        self._save_spending_record(record)
        self._record_period_spend(record["amount"], datetime.fromisoformat(record["timestamp"]))
        self.spending_history.append(record)
        self._enforce_spending_history_cap()
        self.nonce += 1
        self._save_state()

        # Remove from pending storage
        self._remove_pending_operation(operation_id)
        if operation_id in self.pending_operations:
            del self.pending_operations[operation_id]

        return {
            "status": "executed",
            "operation_id": operation_id,
            "transaction_hash": f"0x{_keccak(f'{operation_id}{signature}'.encode()).hex()}",
            "executed_at": record["executed_at"],
        }

    def emergency_pause(self, guardian_address: str) -> dict[str, Any]:
        """
        Emergency pause function (guardian only)

        Args:
            guardian_address: Address of guardian initiating pause

        Returns:
            Pause result
        """
        if guardian_address not in self.config.guardians:
            return {"status": "rejected", "reason": "Not authorized: guardian address not recognized"}

        self.paused = True
        self.emergency_mode = True

        # CRITICAL SECURITY FIX: Save state to persistent storage
        self._save_state()

        return {
            "status": "paused",
            "paused_at": datetime.now(UTC).isoformat(),
            "guardian": guardian_address,
            "message": "Emergency pause activated - all operations halted",
        }

    def emergency_unpause(self, guardian_signatures: list[str]) -> dict[str, Any]:
        """
        Emergency unpause function (requires multiple guardian signatures)

        Args:
            guardian_signatures: Signatures from required guardians

        Returns:
            Unpause result
        """
        # In production, verify all guardian signatures
        required_signatures = len(self.config.guardians)
        if len(guardian_signatures) < required_signatures:
            return {
                "status": "rejected",
                "reason": f"Requires {required_signatures} guardian signatures, got {len(guardian_signatures)}",
            }

        # Verify signatures (simplified)
        # In production, verify each signature matches a guardian address

        self.paused = False
        self.emergency_mode = False

        # CRITICAL SECURITY FIX: Save state to persistent storage
        self._save_state()

        return {
            "status": "unpaused",
            "unpaused_at": datetime.now(UTC).isoformat(),
            "message": "Emergency pause lifted - operations resumed",
        }

    def update_limits(self, new_limits: SpendingLimit, guardian_address: str) -> dict[str, Any]:
        """
        Update spending limits (guardian only)

        Args:
            new_limits: New spending limits
            guardian_address: Address of guardian making the change

        Returns:
            Update result
        """
        if guardian_address not in self.config.guardians:
            return {"status": "rejected", "reason": "Not authorized: guardian address not recognized"}

        old_limits = self.config.limits
        self.config.limits = new_limits

        return {
            "status": "updated",
            "old_limits": old_limits,
            "new_limits": new_limits,
            "updated_at": datetime.now(UTC).isoformat(),
            "guardian": guardian_address,
        }

    def get_spending_status(self) -> dict[str, Any]:
        """Get current spending status and limits"""
        now = datetime.now(UTC)

        return {
            "agent_address": self.agent_address,
            "current_limits": self.config.limits,
            "spent": {
                "current_hour": self._get_spent_in_period("hour", now),
                "current_day": self._get_spent_in_period("day", now),
                "current_week": self._get_spent_in_period("week", now),
            },
            "remaining": {
                "current_hour": self.config.limits.per_hour - self._get_spent_in_period("hour", now),
                "current_day": self.config.limits.per_day - self._get_spent_in_period("day", now),
                "current_week": self.config.limits.per_week - self._get_spent_in_period("week", now),
            },
            "pending_operations": len(self.pending_operations),
            "paused": self.paused,
            "emergency_mode": self.emergency_mode,
            "nonce": self.nonce,
        }

    def get_operation_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """Get operation history"""
        return sorted(self.spending_history, key=lambda x: x["timestamp"], reverse=True)[:limit]

    def get_pending_operations(self) -> list[dict[str, Any]]:
        """Get all pending operations"""
        return list(self.pending_operations.values())


# Factory function for creating guardian contracts
def create_guardian_contract(
    agent_address: str,
    per_transaction: int = 1000,
    per_hour: int = 5000,
    per_day: int = 20000,
    per_week: int = 100000,
    time_lock_threshold: int = 10000,
    time_lock_delay: int = 24,
    guardians: list[str] | None = None,
) -> GuardianContract:
    """
    Create a guardian contract with default security parameters

    Args:
        agent_address: The agent wallet address to protect
        per_transaction: Maximum amount per transaction
        per_hour: Maximum amount per hour
        per_day: Maximum amount per day
        per_week: Maximum amount per week
        time_lock_threshold: Amount that triggers time lock
        time_lock_delay: Time lock delay in hours
        guardians: List of guardian addresses (REQUIRED for security)

    Returns:
        Configured GuardianContract instance

    Raises:
        ValueError: If no guardians are provided or guardians list is insufficient
    """
    # CRITICAL SECURITY FIX: Require proper guardians, never default to agent address
    if guardians is None or not guardians:
        raise ValueError(
            "❌ CRITICAL: Guardians are required for security. "
            "Provide at least 3 trusted guardian addresses different from the agent address."
        )

    # Validate that guardians are different from agent address
    agent_checksum = _to_checksum_address(agent_address)
    guardian_checksums = [_to_checksum_address(g) for g in guardians]

    if agent_checksum in guardian_checksums:
        raise ValueError(
            "❌ CRITICAL: Agent address cannot be used as guardian. Guardians must be independent trusted addresses."
        )

    # Require minimum number of guardians for security
    if len(guardian_checksums) < 3:
        raise ValueError(
            f"❌ CRITICAL: At least 3 guardians required for security, got {len(guardian_checksums)}. "
            "Consider using a multi-sig wallet or trusted service providers."
        )

    limits = SpendingLimit(per_transaction=per_transaction, per_hour=per_hour, per_day=per_day, per_week=per_week)

    time_lock = TimeLockConfig(
        threshold=time_lock_threshold,
        delay_hours=time_lock_delay,
        max_delay_hours=168,  # 1 week max
    )

    config = GuardianConfig(limits=limits, time_lock=time_lock, guardians=[_to_checksum_address(g) for g in guardians])

    return GuardianContract(agent_address, config)


# Example usage and security configurations
CONSERVATIVE_CONFIG = {
    "per_transaction": 100,  # $100 per transaction
    "per_hour": 500,  # $500 per hour
    "per_day": 2000,  # $2,000 per day
    "per_week": 10000,  # $10,000 per week
    "time_lock_threshold": 1000,  # Time lock over $1,000
    "time_lock_delay": 24,  # 24 hour delay
}

AGGRESSIVE_CONFIG = {
    "per_transaction": 1000,  # $1,000 per transaction
    "per_hour": 5000,  # $5,000 per hour
    "per_day": 20000,  # $20,000 per day
    "per_week": 100000,  # $100,000 per week
    "time_lock_threshold": 10000,  # Time lock over $10,000
    "time_lock_delay": 12,  # 12 hour delay
}

HIGH_SECURITY_CONFIG = {
    "per_transaction": 50,  # $50 per transaction
    "per_hour": 200,  # $200 per hour
    "per_day": 1000,  # $1,000 per day
    "per_week": 5000,  # $5,000 per week
    "time_lock_threshold": 500,  # Time lock over $500
    "time_lock_delay": 48,  # 48 hour delay
}
