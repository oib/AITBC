"""#3911 pins — dormant-unbounded containers get hard bounds.

* ``GuardianContract.spending_history`` retains only the newest
  ``MAX_SPENDING_HISTORY_RECORDS`` records (load LIMIT + append-time
  eviction); period-limit checks and history reads are unaffected.
* ``AgentWalletSecurity`` caps ``agent_profiles``/``guardian_contracts``
  (oldest-registration eviction) and ``security_events`` (bounded deque).
* ``gpu_miner_host`` logs through a RotatingFileHandler, not a plain
  FileHandler that grows forever.
"""

from __future__ import annotations


import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aitbc_chain.contracts.agent_wallet_security import AgentWalletSecurity
from aitbc_chain.contracts.guardian_contract import GuardianConfig, GuardianContract, SpendingLimit, TimeLockConfig


def _config() -> GuardianConfig:
    return GuardianConfig(
        limits=SpendingLimit(per_transaction=1000, per_hour=5000, per_day=20000, per_week=100000),
        time_lock=TimeLockConfig(threshold=5000, delay_hours=24, max_delay_hours=168),
        guardians=["0xguardian1", "0xguardian2", "0xguardian3"],
    )


def _record(i: int, when: datetime) -> dict:
    return {
        "operation_id": f"op{i}",
        "to": "0x5e2D7C7A4F8E9B1C3d5A2e8F4c6b8a0D2e4f6A8C",
        "amount": 1,
        "data": "",
        "timestamp": when.isoformat(),
        "executed_at": when.isoformat(),
        "status": "completed",
        "nonce": i,
    }


def test_spending_history_load_is_limited(tmp_path: Path) -> None:
    """_load_spending_history must not materialize the whole table."""
    contract = GuardianContract(
        agent_address="0x1234567890123456789012345678901234567890",
        config=_config(),
        storage_path=str(tmp_path),
    )
    cap = contract.MAX_SPENDING_HISTORY_RECORDS
    base = datetime.now(UTC)
    with sqlite3.connect(contract.db_path) as conn:
        conn.executemany(
            "INSERT INTO spending_history (operation_id, agent_address, to_address, amount, data, timestamp, executed_at, status, nonce) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"op{i}",
                    contract.agent_address,
                    "0xto",
                    1,
                    "",
                    (base - timedelta(minutes=i)).isoformat(),
                    "",
                    "completed",
                    i,
                )
                for i in range(cap + 100)
            ],
        )
        conn.commit()

    contract2 = GuardianContract(
        agent_address="0x1234567890123456789012345678901234567890",
        config=_config(),
        storage_path=str(tmp_path),
    )
    assert len(contract2.spending_history) == cap
    # Newest records survive: op0 (most recent) present, oldest evicted.
    assert contract2.spending_history[0]["operation_id"] == "op0"
    assert all(r["operation_id"] != f"op{cap + 99}" for r in contract2.spending_history)


def test_spending_history_append_evicts_oldest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(GuardianContract, "MAX_SPENDING_HISTORY_RECORDS", 10)
    contract = GuardianContract(
        agent_address="0x1234567890123456789012345678901234567890",
        config=_config(),
        storage_path=str(tmp_path),
    )
    base = datetime.now(UTC)
    contract.spending_history = [_record(i, base - timedelta(hours=100 - i)) for i in range(15)]
    contract._enforce_spending_history_cap()
    assert len(contract.spending_history) == 10
    # Oldest five (op0..op4) evicted; newest ten kept.
    ids = {r["operation_id"] for r in contract.spending_history}
    assert ids == {f"op{i}" for i in range(5, 15)}


def test_agent_wallet_security_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Registry + event containers are bounded; oldest evicts first."""
    monkeypatch.setattr(AgentWalletSecurity, "MAX_PROTECTED_AGENTS", 3)
    monkeypatch.setattr(AgentWalletSecurity, "MAX_SECURITY_EVENTS", 5)
    monkeypatch.setenv("HOME", str(tmp_path))  # guardian DBs land under tmp

    mgr = AgentWalletSecurity()
    agents = [f"0x{i:040x}" for i in range(5)]
    for agent in agents:
        guardians = [f"0x{0xA000 + j:040x}" for j in range(3)]
        result = mgr.register_agent(agent, security_level="conservative", guardian_addresses=guardians)
        assert result["status"] == "registered", result

    assert len(mgr.agent_profiles) == 3
    assert len(mgr.guardian_contracts) == 3
    # Oldest registrations evicted; agents 2, 3, 4 survive (cap = 3).
    for agent in agents[2:]:
        assert agent in mgr.agent_profiles
        assert agent in mgr.guardian_contracts
    assert agents[0] not in mgr.agent_profiles
    assert agents[0] not in mgr.guardian_contracts

    for _ in range(20):
        mgr._log_security_event(event_type="test", agent_address="0x0")
    assert len(mgr.security_events) == 5


def test_gpu_miner_host_uses_rotating_handler() -> None:
    """Source-level pin: importing the script has side effects (mkdir, basicConfig),
    so assert the handler wiring textually like the 5xx-hardening scan does."""
    src = (Path(__file__).resolve().parents[3] / "scripts/services/gpu/gpu_miner_host.py").read_text()
    assert "RotatingFileHandler" in src
    assert "logging.FileHandler(LOG_PATH)" not in src
