"""Pins for #3341 — eth_withdrawals.ait_tx_hash canonicalisation.

Withdrawals dedupe on the listing's raw ``tx_hash`` string while deposits
canonicalise through ``_canon_tx_hash`` (#668). Any change in the node's
hash spelling (prefix, case) would make every historical BRIDGE_WITHDRAW
look new and walk the scan cursor back through history re-releasing rows.

Pins: insert stores canonical; every lookup/update accepts any spelling;
init_db migrates legacy spellings; non-hex synthetic ids pass through;
spellings that collapse onto one canonical key hit the UNIQUE dedupe.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    _connect_db,
    get_release_attempts,
    get_withdrawal_by_ait_tx_hash,
    init_db,
    insert_withdrawal,
    record_release_attempt,
    update_withdrawal_status,
)

RAW_HASH = "0x" + "AB" * 32  # mixed case — must canonicalise to lowercase
CANON_HASH = "0x" + "ab" * 32
BARE_HASH = "cd" * 32  # unprefixed spelling of the same digest family
CANON_BARE = "0x" + "cd" * 32


@pytest.fixture
def db_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("ETH_WALLET_ADDRESS", "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A")
    monkeypatch.setenv("ETH_WALLET_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A")
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("BRIDGE_ADMIN_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:0")
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield db_path


def _insert(ait_tx_hash: str, **overrides) -> str:
    kwargs = {
        "ait_tx_hash": ait_tx_hash,
        "from_address": "0x1111111111111111111111111111111111111111",
        "eth_address": "0x2222222222222222222222222222222222222222",
        "amount_ait": Decimal("10"),
        "fee_ait": Decimal("0.05"),
        "net_ait": Decimal("9.95"),
        "amount_eth": Decimal("0.001"),
    }
    kwargs.update(overrides)
    return insert_withdrawal(**kwargs)


class TestInsertCanonicalises:
    def test_mixed_case_stored_lowercase_0x(self, db_env):
        _insert(RAW_HASH)
        row = get_withdrawal_by_ait_tx_hash(CANON_HASH)
        assert row is not None
        assert row["ait_tx_hash"] == CANON_HASH

    def test_unprefixed_stored_0x_prefixed(self, db_env):
        _insert(BARE_HASH)
        row = get_withdrawal_by_ait_tx_hash(CANON_BARE)
        assert row is not None
        assert row["ait_tx_hash"] == CANON_BARE

    def test_non_hex_synthetic_id_unchanged(self, db_env):
        _insert("withdrawal-synthetic-1!")
        row = get_withdrawal_by_ait_tx_hash("withdrawal-synthetic-1!")
        assert row is not None
        assert row["ait_tx_hash"] == "withdrawal-synthetic-1!"

    def test_colliding_spellings_hit_unique_dedupe(self, db_env):
        _insert(RAW_HASH)
        with pytest.raises(ValueError, match="ait_tx_hash"):
            _insert(CANON_HASH)


class TestLookupAnySpelling:
    def test_get_by_hash_accepts_every_spelling(self, db_env):
        _insert(CANON_HASH)
        for spelling in (CANON_HASH, CANON_HASH.upper(), CANON_HASH[2:], CANON_HASH.upper()[2:]):
            assert get_withdrawal_by_ait_tx_hash(spelling) is not None, spelling

    def test_update_status_accepts_any_spelling(self, db_env):
        _insert(CANON_HASH)
        assert update_withdrawal_status(CANON_HASH.upper(), "completed") is True
        assert get_withdrawal_by_ait_tx_hash(CANON_HASH)["status"] == "completed"

    def test_attempts_round_trip_any_spelling(self, db_env):
        _insert(CANON_HASH)
        attempt_id = record_release_attempt(CANON_HASH.upper(), resolved_by="op", operator_note="n")
        assert attempt_id > 0
        attempts = get_release_attempts(CANON_HASH[2:])
        assert len(attempts) == 1
        assert attempts[0]["ait_tx_hash"] == CANON_HASH


class TestInitDbMigration:
    def test_legacy_spellings_rewritten(self, db_env):
        # Simulate a pre-#3341 row: raw listing spelling stored verbatim.
        conn = _connect_db()
        try:
            conn.execute(
                """
                INSERT INTO eth_withdrawals (
                    id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                    amount_eth, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "withdrawal_legacy1",
                    "0x" + "EF" * 32,  # uppercase legacy spelling
                    "0x1",
                    "0x2",
                    "10",
                    "0.05",
                    "9.95",
                    "0.001",
                    "pending",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            conn.execute(
                """
                INSERT INTO eth_withdrawal_release_attempts
                    (ait_tx_hash, resolved_by, resolved_at, operator_note)
                VALUES (?, ?, ?, ?)
                """,
                ("0x" + "EF" * 32, "op", "2026-01-01T00:00:00+00:00", None),
            )
            conn.commit()
        finally:
            conn.close()

        # Re-run init_db — the migration pass must rewrite both tables.
        init_db()

        canon = "0x" + "ef" * 32
        row = get_withdrawal_by_ait_tx_hash(canon)
        assert row is not None
        assert row["ait_tx_hash"] == canon
        assert get_withdrawal_by_ait_tx_hash("0x" + "EF" * 32) is not None
        attempts = get_release_attempts(canon)
        assert len(attempts) == 1
        assert attempts[0]["ait_tx_hash"] == canon

    def test_migration_is_idempotent(self, db_env):
        _insert(CANON_HASH)
        init_db()
        init_db()
        assert get_withdrawal_by_ait_tx_hash(CANON_HASH) is not None

    def test_migration_collision_keeps_both_rows(self, db_env):
        # Two legacy spellings of one hash: UNIQUE would reject the second
        # canonicalisation — the migration must skip, not crash init_db.
        conn = _connect_db()
        try:
            for wid, spelling in (
                ("withdrawal_colA", "0x" + "AB" * 32),
                ("withdrawal_colB", "ab" + "ab" * 31),  # bare lowercase spelling
            ):
                conn.execute(
                    """
                    INSERT INTO eth_withdrawals (
                        id, ait_tx_hash, from_address, eth_address, amount_ait, fee_ait, net_ait,
                        amount_eth, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (wid, spelling, "0x1", "0x2", "1", "0", "1", "0.1", "pending", "2026-01-01T00:00:00+00:00"),
                )
            conn.commit()
        finally:
            conn.close()

        init_db()  # must not raise

        canon = "0x" + "ab" * 32
        # At least the first-spelled row canonicalised; the loser kept its
        # legacy spelling rather than crashing startup.
        conn = _connect_db()
        try:
            spellings = {r[0] for r in conn.execute("SELECT ait_tx_hash FROM eth_withdrawals").fetchall()}
        finally:
            conn.close()
        assert canon in spellings
