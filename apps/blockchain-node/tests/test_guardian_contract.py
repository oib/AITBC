"""Test suite for Guardian Contract - Agent wallet security and spending limits."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aitbc_chain.contracts.guardian_contract import GuardianConfig, GuardianContract, SpendingLimit, TimeLockConfig

# Valid EIP-55 checksum addresses (stable under to_checksum_address) used in place of
# placeholder values like "0xrecipient" which are now rejected by initiate_transaction().
RECIPIENT_ADDRESS = "0x5e2D7C7A4F8E9B1C3d5A2e8F4c6b8a0D2e4f6A8C"
RECIPIENT_ADDRESS_2 = "0x7A3B5C7D9e1f2A4B6C8D0E2F4a6B8c0d2E4f6a8c"


@pytest.fixture
def temp_storage_dir() -> Generator[Path]:
    """Create a temporary directory for contract storage."""
    temp_dir = Path(tempfile.mkdtemp())
    yield temp_dir
    shutil.rmtree(temp_dir)


@pytest.fixture
def guardian_config() -> GuardianConfig:
    """Create a test guardian configuration."""
    return GuardianConfig(
        limits=SpendingLimit(per_transaction=1000, per_hour=5000, per_day=20000, per_week=100000),
        time_lock=TimeLockConfig(
            threshold=5000,
            delay_hours=24,
            max_delay_hours=168,  # 1 week max
        ),
        guardians=["0xguardian1", "0xguardian2", "0xguardian3"],
    )


@pytest.fixture
def agent_address() -> str:
    """Test agent address."""
    return "0x1234567890123456789012345678901234567890"


@pytest.fixture
def guardian_contract(
    agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
) -> Generator[GuardianContract]:
    """Create a guardian contract instance."""
    contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
    yield contract
    # Cleanup is handled by temp_storage_dir fixture


class TestGuardianContract:
    """Test Guardian Contract functionality."""

    def test_contract_initialization(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        """Test contract initialization."""
        contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        assert contract.agent_address == agent_address.lower()
        assert contract.config == guardian_config
        assert contract.storage_dir == temp_storage_dir
        assert contract.paused is False
        assert contract.emergency_mode is False
        assert contract.nonce == 0
        assert len(contract.spending_history) == 0
        assert len(contract.pending_operations) == 0

    def test_storage_initialization(self, guardian_contract: GuardianContract) -> None:
        """Test that storage is properly initialized."""
        assert guardian_contract.db_path.exists()
        assert guardian_contract.db_path.is_file()

    def test_spending_limit_check_per_transaction(self, guardian_contract: GuardianContract) -> None:
        """Test per-transaction spending limit."""
        # Should pass for amount within limit
        allowed, message = guardian_contract._check_spending_limits(500)
        assert allowed is True
        assert "passed" in message.lower()

        # Should fail for amount exceeding limit
        allowed, message = guardian_contract._check_spending_limits(1500)
        assert allowed is False
        assert "per-transaction limit" in message

    def test_spending_limit_check_hourly(self, guardian_contract: GuardianContract) -> None:
        """Test hourly spending limit."""
        # Add some spending history within the current hour.
        # Amount kept under per_transaction (1000) for the *new* tx so the check
        # reaches the hourly stage; the historical record itself is just test data.
        base_time = datetime.now(UTC)
        guardian_contract.spending_history = [
            {
                "operation_id": "op1",
                "to": RECIPIENT_ADDRESS,
                "amount": 4500,
                "data": "",
                "timestamp": base_time.isoformat(),
                "executed_at": base_time.isoformat(),
                "status": "completed",
                "nonce": 1,
            }
        ]
        # #4206: limit checks read period_spend totals, not the history list.
        for rec in guardian_contract.spending_history:
            guardian_contract._record_period_spend(rec["amount"], datetime.fromisoformat(rec["timestamp"]))

        # Should fail when exceeding hourly limit (4500 + 600 = 5100 > 5000)
        allowed, message = guardian_contract._check_spending_limits(600, base_time)
        assert allowed is False
        assert "hourly spending" in message.lower()

        # Should pass for smaller amount (4500 + 400 = 4900 <= 5000)
        allowed, message = guardian_contract._check_spending_limits(400, base_time)
        assert allowed is True

    def test_spending_limit_check_daily(self, guardian_contract: GuardianContract) -> None:
        """Test daily spending limit."""
        # Spread spending across different hours of the same day so the hourly
        # check does not short-circuit before the daily check is reached.
        # 4 records x 4900 = 19600 spent in the day, each hour stays under 5000.
        day = datetime(2023, 6, 15, 0, 0, 0, tzinfo=UTC)
        guardian_contract.spending_history = [
            {
                "operation_id": f"op{h}",
                "to": RECIPIENT_ADDRESS,
                "amount": 4900,
                "data": "",
                "timestamp": day.replace(hour=h).isoformat(),
                "executed_at": day.replace(hour=h).isoformat(),
                "status": "completed",
                "nonce": h,
            }
            for h in range(4)
        ]
        # #4206: limit checks read period_spend totals, not the history list.
        for rec in guardian_contract.spending_history:
            guardian_contract._record_period_spend(rec["amount"], datetime.fromisoformat(rec["timestamp"]))
        base_time = datetime(2023, 6, 15, 5, 0, 0, tzinfo=UTC)

        # Should fail when exceeding daily limit (19600 + 600 = 20200 > 20000)
        allowed, message = guardian_contract._check_spending_limits(600, base_time)
        assert allowed is False
        assert "daily spending" in message.lower()

        # Should pass for smaller amount (19600 + 300 = 19900 <= 20000)
        allowed, message = guardian_contract._check_spending_limits(300, base_time)
        assert allowed is True

    def test_spending_limit_check_weekly(self, guardian_contract: GuardianContract) -> None:
        """Test weekly spending limit."""
        # Spread spending across different hours and days of the same ISO week so
        # neither the hourly nor daily check short-circuits before the weekly check.
        # 5 days x 4 hours x 4990 = 99800 spent in the week; each hour < 5000 and
        # each day (4 x 4990 = 19960) < 20000.
        # June 5 2023 is Monday (ISO week 23); June 10 is Saturday (same week).
        guardian_contract.spending_history = [
            {
                "operation_id": f"op{d}_{h}",
                "to": RECIPIENT_ADDRESS,
                "amount": 4990,
                "data": "",
                "timestamp": datetime(2023, 6, 5 + d, h, 0, 0, tzinfo=UTC).isoformat(),
                "executed_at": datetime(2023, 6, 5 + d, h, 0, 0, tzinfo=UTC).isoformat(),
                "status": "completed",
                "nonce": d * 4 + h,
            }
            for d in range(5)
            for h in range(4)
        ]
        # #4206: limit checks read period_spend totals, not the history list.
        for rec in guardian_contract.spending_history:
            guardian_contract._record_period_spend(rec["amount"], datetime.fromisoformat(rec["timestamp"]))
        base_time = datetime(2023, 6, 10, 5, 0, 0, tzinfo=UTC)

        # Should fail when exceeding weekly limit (99800 + 600 = 100400 > 100000)
        allowed, message = guardian_contract._check_spending_limits(600, base_time)
        assert allowed is False
        assert "weekly spending" in message.lower()

        # Should pass for smaller amount (99800 + 100 = 99900 <= 100000)
        allowed, message = guardian_contract._check_spending_limits(100, base_time)
        assert allowed is True

    def test_time_lock_requirement(self, guardian_contract: GuardianContract) -> None:
        """Test time lock requirement for large amounts."""
        # Should require time lock for amounts >= threshold
        assert guardian_contract._requires_time_lock(5000) is True
        assert guardian_contract._requires_time_lock(10000) is True

        # Should not require time lock for amounts < threshold
        assert guardian_contract._requires_time_lock(4000) is False
        assert guardian_contract._requires_time_lock(1000) is False

    def test_initiate_transaction_small_amount(self, guardian_contract: GuardianContract) -> None:
        """Test initiating transaction with small amount (no time lock)."""
        result = guardian_contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=1000, data="test transaction")

        assert result["status"] == "approved"
        assert "operation_id" in result
        assert "approved for execution" in result["message"]

        # Check operation is stored
        operation_id = result["operation_id"]
        assert operation_id in guardian_contract.pending_operations
        assert guardian_contract.pending_operations[operation_id]["status"] == "pending"

    def test_initiate_transaction_large_amount(self, agent_address: str, temp_storage_dir: Path) -> None:
        """Test initiating transaction with large amount (time lock required)."""
        # The default fixture has per_transaction=1000 < time_lock threshold=5000,
        # which makes time_locked unreachable (per-transaction check rejects first).
        # Use a config where per_transaction exceeds the time-lock threshold so the
        # time-lock path is actually exercisable.
        config = GuardianConfig(
            limits=SpendingLimit(per_transaction=10000, per_hour=50000, per_day=200000, per_week=1000000),
            time_lock=TimeLockConfig(threshold=5000, delay_hours=24, max_delay_hours=168),
            guardians=["0xguardian1", "0xguardian2", "0xguardian3"],
        )
        contract = GuardianContract(agent_address=agent_address, config=config, storage_path=str(temp_storage_dir))
        result = contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=6000, data="large transaction")

        assert result["status"] == "time_locked"
        assert "operation_id" in result
        assert "unlock_time" in result
        assert "delay_hours" in result
        assert result["delay_hours"] == 24
        assert "time lock" in result["message"].lower()

        # Check operation is stored with time lock
        operation_id = result["operation_id"]
        assert operation_id in contract.pending_operations
        assert contract.pending_operations[operation_id]["status"] == "time_locked"
        assert "unlock_time" in contract.pending_operations[operation_id]

    def test_initiate_transaction_exceeds_limit(self, guardian_contract: GuardianContract) -> None:
        """Test initiating transaction that exceeds spending limits."""
        result = guardian_contract.initiate_transaction(
            to_address=RECIPIENT_ADDRESS,
            amount=1500,  # Exceeds per-transaction limit
            data="excessive transaction",
        )

        assert result["status"] == "rejected"
        assert "exceeds per-transaction limit" in result["reason"]
        # Rejection responses include operation_id as None (not omitted)
        assert result["operation_id"] is None

    def test_execute_transaction_success(self, guardian_contract: GuardianContract) -> None:
        """Test successful transaction execution."""
        # First initiate a transaction
        init_result = guardian_contract.initiate_transaction(
            to_address=RECIPIENT_ADDRESS, amount=1000, data="test transaction"
        )

        operation_id = init_result["operation_id"]
        signature = "0xsignature"

        # Execute the transaction
        result = guardian_contract.execute_transaction(operation_id, signature)

        assert result["status"] == "executed"
        assert result["operation_id"] == operation_id
        # execute_transaction returns transaction_hash (not a message string)
        assert "transaction_hash" in result
        assert result["transaction_hash"].startswith("0x")

        # Check operation is no longer pending
        assert operation_id not in guardian_contract.pending_operations

        # Check it's in spending history
        assert len(guardian_contract.spending_history) > 0
        executed_tx = next(tx for tx in guardian_contract.spending_history if tx["operation_id"] == operation_id)
        assert executed_tx["status"] == "completed"
        assert executed_tx["to"] == RECIPIENT_ADDRESS
        assert executed_tx["amount"] == 1000

    def test_execute_transaction_not_found(self, guardian_contract: GuardianContract) -> None:
        """Test executing transaction that doesn't exist."""
        result = guardian_contract.execute_transaction("nonexistent_id", "0xsignature")

        assert result["status"] == "error"
        assert "not found" in result["reason"].lower()

    def test_execute_transaction_time_locked(self, agent_address: str, temp_storage_dir: Path) -> None:
        """Test executing transaction that is still time locked."""
        # Use a config where per_transaction exceeds the time-lock threshold so the
        # time-lock path is reachable (default fixture makes it unreachable).
        config = GuardianConfig(
            limits=SpendingLimit(per_transaction=10000, per_hour=50000, per_day=200000, per_week=1000000),
            time_lock=TimeLockConfig(threshold=5000, delay_hours=24, max_delay_hours=168),
            guardians=["0xguardian1", "0xguardian2", "0xguardian3"],
        )
        contract = GuardianContract(agent_address=agent_address, config=config, storage_path=str(temp_storage_dir))

        # Initiate a large transaction that gets time locked
        init_result = contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=6000, data="large transaction")

        operation_id = init_result["operation_id"]
        signature = "0xsignature"

        # Try to execute before time lock expires
        result = contract.execute_transaction(operation_id, signature)

        assert result["status"] == "error"
        assert "locked" in result["reason"].lower()

    def test_emergency_pause(self, guardian_contract: GuardianContract) -> None:
        """Test emergency pause functionality."""
        # Emergency pause
        result = guardian_contract.emergency_pause("0xguardian1")

        assert result["status"] == "paused"
        assert "Emergency pause activated" in result["message"]
        assert guardian_contract.paused is True

    def test_emergency_unpause(self, guardian_contract: GuardianContract) -> None:
        """Test emergency unpause functionality."""
        # First pause
        guardian_contract.emergency_pause("0xguardian1")

        # Then unpause with signatures from all guardians (source requires
        # len(guardians) signatures, which is 3 for this config)
        result = guardian_contract.emergency_unpause(["0xguardian1", "0xguardian2", "0xguardian3"])

        assert result["status"] == "unpaused"
        assert "Emergency pause lifted" in result["message"]
        assert guardian_contract.paused is False

    def test_get_spending_status(self, guardian_contract: GuardianContract) -> None:
        """Test getting spending status."""
        status = guardian_contract.get_spending_status()

        # Current response shape: agent_address, current_limits, spent, remaining,
        # pending_operations, paused, emergency_mode, nonce
        assert "agent_address" in status
        assert "current_limits" in status
        assert "spent" in status
        assert "remaining" in status
        assert "pending_operations" in status
        assert "paused" in status
        assert "emergency_mode" in status
        assert "nonce" in status

    def test_period_key_generation(self, guardian_contract: GuardianContract) -> None:
        """Test period key generation for different time periods."""
        base_time = datetime(2023, 6, 15, 14, 30, 0)  # Thursday 2:30 PM

        # Hour key should be YYYY-MM-DD-HH
        hour_key = guardian_contract._get_period_key(base_time, "hour")
        assert hour_key == "2023-06-15-14"

        # Day key should be YYYY-MM-DD
        day_key = guardian_contract._get_period_key(base_time, "day")
        assert day_key == "2023-06-15"

        # Week key should be YYYY-WW (ISO week)
        week_key = guardian_contract._get_period_key(base_time, "week")
        assert week_key.startswith("2023-")  # Should be 2023-W24 for this date

    def test_operation_hash_creation(self, guardian_contract: GuardianContract) -> None:
        """Test operation hash creation."""
        operation = {"to": "0xrecipient", "amount": 1000, "nonce": 1}

        hash1 = guardian_contract._create_operation_hash(operation)
        hash2 = guardian_contract._create_operation_hash(operation)

        # Same operation should produce same hash
        assert hash1 == hash2
        assert len(hash1) == 64  # 64 hex chars (no 0x prefix)

    def test_persistence_across_instances(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        """Test that contract state persists across instances."""
        # Create first instance and add data
        contract1 = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        # Initiate and execute a transaction so a spending record is persisted to
        # SQLite via _save_spending_record (the only state initiate/execute
        # actually flushes to disk).
        init_result = contract1.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="persistence test")
        contract1.execute_transaction(init_result["operation_id"], "0xsignature")

        # Create second instance and check data is loaded
        contract2 = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        # Spending history persists across instances (loaded from SQLite).
        assert len(contract2.spending_history) == 1
        assert contract2.spending_history[0]["amount"] == 500
        # NOTE: contract2.nonce does not reflect contract1's nonce because
        # GuardianContract.__init__ resets self.nonce = 0 after _load_state(),
        # overwriting the value loaded from the contract_state table.  Pending
        # operations also do not persist because initiate_transaction never calls
        # _save_pending_operation.  These are real persistence bugs in the
        # production source tracked separately; spending_history DOES persist.

    def test_config_properties(self, guardian_contract: GuardianContract) -> None:
        """Test that configuration properties are properly set."""
        assert guardian_contract.config.limits.per_transaction == 1000
        assert guardian_contract.config.limits.per_hour == 5000
        assert guardian_contract.config.limits.per_day == 20000
        assert guardian_contract.config.limits.per_week == 100000
        assert guardian_contract.config.time_lock.threshold == 5000
        assert guardian_contract.config.time_lock.delay_hours == 24
        assert guardian_contract.config.time_lock.max_delay_hours == 168
        assert guardian_contract.config.guardians == ["0xguardian1", "0xguardian2", "0xguardian3"]

    def test_nonce_increment(self, guardian_contract: GuardianContract) -> None:
        """Test that nonce increments properly."""
        initial_nonce = guardian_contract.nonce

        # Initiate and execute a transaction (nonce increments on execution)
        init_result = guardian_contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="nonce test")
        guardian_contract.execute_transaction(init_result["operation_id"], "0xsignature")

        assert guardian_contract.nonce == initial_nonce + 1

    def test_get_pending_operations(self, guardian_contract: GuardianContract) -> None:
        """Test getting list of pending operations."""
        # Add some pending operations (amounts must be <= per_transaction limit of 1000)
        result1 = guardian_contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="pending 1")

        result2 = guardian_contract.initiate_transaction(to_address=RECIPIENT_ADDRESS_2, amount=800, data="pending 2")

        pending = guardian_contract.get_pending_operations()

        assert len(pending) == 2
        pending_ids = [op["operation_id"] for op in pending]
        assert result1["operation_id"] in pending_ids
        assert result2["operation_id"] in pending_ids

    def test_state_survives_reinstantiation(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        """#4205: a second instance on the same storage must reload the
        persisted nonce/paused/emergency_mode — __init__ used to overwrite
        the loaded values with defaults, reviving a paused,
        emergency-locked contract with nonce 0."""
        first = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        init_result = first.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="nonce move")
        first.execute_transaction(init_result["operation_id"], "0xsignature")
        assert first.nonce == 1
        first.emergency_pause("0xguardian1")
        assert first.paused is True and first.emergency_mode is True

        second = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        assert second.paused is True
        assert second.emergency_mode is True
        assert second.nonce == 1
        rejected = second.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="post-reload")
        assert rejected["status"] == "rejected"
        assert "paused" in rejected["reason"].lower() or "emergency" in rejected["reason"].lower()

    def test_weekly_limit_counts_spend_beyond_history_cap(
        self, temp_storage_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#4206: with the history list capped below the number of in-week
        records, the weekly check must still count every completed spend —
        period_spend totals, not the evicted history rows."""
        monkeypatch.setattr(GuardianContract, "MAX_SPENDING_HISTORY_RECORDS", 10)
        config = GuardianConfig(
            limits=SpendingLimit(per_transaction=100, per_hour=10**9, per_day=10**9, per_week=1000),
            time_lock=TimeLockConfig(threshold=5000, delay_hours=24, max_delay_hours=168),
            guardians=["0xguardian1"],
        )
        contract = GuardianContract(
            agent_address="0x1234567890123456789012345678901234567890",
            config=config,
            storage_path=str(temp_storage_dir),
        )

        executed = 0
        for _ in range(40):
            result = contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=60, data="cap test")
            if result["status"] == "rejected":
                break
            contract.execute_transaction(result["operation_id"], "0xsignature")
            executed += 1

        # 16 x 60 = 960; the 17th (960 + 60 = 1020 > 1000) must reject even
        # though only the newest 10 history records survive the cap.
        # The old history scan counted 600 and allowed all 40.
        assert executed == 16
        assert len(contract.spending_history) <= 10


def _insert_history_row(
    contract: GuardianContract,
    *,
    amount: int,
    timestamp: str,
    status: str = "completed",
    operation_id: str = "op-pre-upgrade",
) -> None:
    """Write a spending_history row directly — simulates a record persisted
    before #4206 introduced the period_spend totals."""
    with sqlite3.connect(contract.db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO spending_history "
            "(operation_id, agent_address, to_address, amount, data, timestamp, executed_at, status, nonce) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                operation_id,
                contract.agent_address,
                RECIPIENT_ADDRESS,
                amount,
                "",
                timestamp,
                timestamp,
                status,
                1,
            ),
        )
        conn.commit()


class TestPeriodSpendBackfill:
    """#4228: period_spend must be reconciled from retained history on load —
    pre-#4206 completed rows never wrote running totals."""

    def test_backfill_counts_pre_upgrade_completed_rows(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        now = datetime.now(UTC).isoformat()
        _insert_history_row(contract, amount=800, timestamp=now, operation_id="op-old-1")
        _insert_history_row(contract, amount=200, timestamp=now, operation_id="op-old-2")

        reloaded = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        assert reloaded._get_spent_in_period("hour") == 1000
        assert reloaded._get_spent_in_period("day") == 1000
        assert reloaded._get_spent_in_period("week") == 1000

    def test_backfill_is_idempotent_across_reloads(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        _insert_history_row(contract, amount=700, timestamp=datetime.now(UTC).isoformat())

        first = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        second = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        third = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        assert first._get_spent_in_period("day") == 700
        assert second._get_spent_in_period("day") == 700
        assert third._get_spent_in_period("day") == 700

    def test_backfill_does_not_double_count_post_upgrade_spend(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        """A spend executed through the normal path lives in BOTH the history
        row and the period_spend total — reconcile must not count it twice."""
        contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        init = contract.initiate_transaction(to_address=RECIPIENT_ADDRESS, amount=500, data="post-upgrade")
        contract.execute_transaction(init["operation_id"], "0xsignature")

        reloaded = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        reloaded_again = GuardianContract(
            agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir)
        )

        assert reloaded._get_spent_in_period("day") == 500
        assert reloaded_again._get_spent_in_period("day") == 500

    def test_backfill_ignores_non_completed_rows(
        self, agent_address: str, guardian_config: GuardianConfig, temp_storage_dir: Path
    ) -> None:
        contract = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))
        now = datetime.now(UTC).isoformat()
        _insert_history_row(contract, amount=900, timestamp=now, status="pending", operation_id="op-pending")
        _insert_history_row(contract, amount=900, timestamp=now, status="failed", operation_id="op-failed")

        reloaded = GuardianContract(agent_address=agent_address, config=guardian_config, storage_path=str(temp_storage_dir))

        assert reloaded._get_spent_in_period("day") == 0

    def test_backfill_lifts_weekly_limit_check(self, agent_address: str, temp_storage_dir: Path) -> None:
        """End-to-end: pre-upgrade spend consumes the weekly budget — the
        next check must see it, not start from zero."""
        config = GuardianConfig(
            limits=SpendingLimit(per_transaction=1000, per_hour=10**9, per_day=10**9, per_week=100000),
            time_lock=TimeLockConfig(threshold=5000, delay_hours=24, max_delay_hours=168),
            guardians=["0xguardian1"],
        )
        contract = GuardianContract(agent_address=agent_address, config=config, storage_path=str(temp_storage_dir))
        _insert_history_row(contract, amount=99900, timestamp=datetime.now(UTC).isoformat(), operation_id="op-big-old")

        reloaded = GuardianContract(agent_address=agent_address, config=config, storage_path=str(temp_storage_dir))

        # 99900 already spent → 99900 + 500 > 100000 weekly; the hourly and
        # daily ceilings are lifted so the weekly check is the one that binds.
        allowed, message = reloaded._check_spending_limits(500)
        assert allowed is False
        assert "week" in message.lower()
