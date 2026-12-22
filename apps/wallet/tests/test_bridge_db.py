"""Tests for wallet bridge database helpers.

Covers:
- init_db creates the required tables (eth_deposits, eth_withdrawals)
- insert_withdrawal and round-trip lookup
- get_pending_withdrawals status filtering
- get_all_withdrawals pagination
- update_withdrawal_status for completed, refunded and failed flows
- deposit helpers remain usable on the shared bridge DB
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    init_db,
    insert_deposit,
    insert_withdrawal,
    get_pending_withdrawals,
    get_all_withdrawals,
    get_withdrawal_by_ait_tx_hash,
    update_withdrawal_status,
    get_deposit_by_id,
    get_deposits_by_recipient,
    update_deposit_status,
    update_deposit_tx_hash,
)


@pytest.fixture
def bridge_db(tmp_path: Path):
    """A fresh bridge DB in a temporary directory."""
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield str(db_path)


class TestBridgeWithdrawalDb:
    """Round-trip tests for eth_withdrawals helpers."""

    def test_init_db_creates_withdrawal_table(self, bridge_db):
        """init_db must create eth_withdrawals with the expected columns."""
        import sqlite3

        conn = sqlite3.connect(bridge_db)
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(eth_withdrawals)")
        columns = {row[1] for row in cursor.fetchall()}
        conn.close()

        expected = {
            "id",
            "ait_tx_hash",
            "from_address",
            "eth_address",
            "amount_ait",
            "fee_ait",
            "net_ait",
            "amount_eth",
            "status",
            "eth_tx_hash",
            "refund_tx_hash",
            "error",
            "created_at",
            "released_at",
            "completed_at",
            "refunded_at",
        }
        assert expected.issubset(columns)

    def test_insert_and_lookup_withdrawal(self, bridge_db):
        withdrawal_id = insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )

        assert withdrawal_id.startswith("withdrawal_")

        record = get_withdrawal_by_ait_tx_hash("0xa" * 64)
        assert record is not None
        assert record["from_address"] == "0x1111111111111111111111111111111111111111"
        assert record["eth_address"] == "0x2222222222222222222222222222222222222222"
        assert record["status"] == "pending"
        assert Decimal(str(record["amount_ait"])) == Decimal("1.0")

    def test_get_pending_withdrawals_filters_status(self, bridge_db):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )
        insert_withdrawal(
            ait_tx_hash="0xb" * 64,
            from_address="0x3333333333333333333333333333333333333333",
            eth_address="0x4444444444444444444444444444444444444444",
            amount_ait=Decimal("2.0"),
            fee_ait=Decimal("0.01"),
            net_ait=Decimal("1.99"),
            amount_eth=Decimal("0.0002"),
            status="completed",
        )
        insert_withdrawal(
            ait_tx_hash="0xc" * 64,
            from_address="0x5555555555555555555555555555555555555555",
            eth_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("3.0"),
            fee_ait=Decimal("0.015"),
            net_ait=Decimal("2.985"),
            amount_eth=Decimal("0.0003"),
            status="insufficient_reserve",
        )

        pending = get_pending_withdrawals()
        ait_hashes = {w["ait_tx_hash"] for w in pending}
        assert "0xa" * 64 in ait_hashes
        assert "0xc" * 64 in ait_hashes
        assert "0xb" * 64 not in ait_hashes

    def test_get_all_withdrawals_pagination(self, bridge_db):
        for i in range(3):
            insert_withdrawal(
                ait_tx_hash=f"0x{i:02d}" + "0" * 62,
                from_address="0x1111111111111111111111111111111111111111",
                eth_address="0x2222222222222222222222222222222222222222",
                amount_ait=Decimal("1.0"),
                fee_ait=Decimal("0.005"),
                net_ait=Decimal("0.995"),
                amount_eth=Decimal("0.0001"),
            )

        all_records = get_all_withdrawals(limit=2, offset=0)
        assert len(all_records) == 2

    def test_update_withdrawal_status_to_completed(self, bridge_db):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )

        ok = update_withdrawal_status(
            ait_tx_hash="0xa" * 64,
            status="completed",
            eth_tx_hash="0xeth" * 11,
        )
        assert ok

        record = get_withdrawal_by_ait_tx_hash("0xa" * 64)
        assert record["status"] == "completed"
        assert record["eth_tx_hash"] == "0xeth" * 11
        assert record["completed_at"] is not None

    def test_update_withdrawal_status_to_refunded(self, bridge_db):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )

        ok = update_withdrawal_status(
            ait_tx_hash="0xa" * 64,
            status="refunded",
            refund_tx_hash="0xrefund" * 9,
            error="release timed out",
        )
        assert ok

        record = get_withdrawal_by_ait_tx_hash("0xa" * 64)
        assert record["status"] == "refunded"
        assert record["refund_tx_hash"] == "0xrefund" * 9
        assert record["error"] == "release timed out"

    def test_update_withdrawal_status_failed(self, bridge_db):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1.0"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )

        ok = update_withdrawal_status(
            ait_tx_hash="0xa" * 64,
            status="failed",
            error="insufficient reserve",
        )
        assert ok

        record = get_withdrawal_by_ait_tx_hash("0xa" * 64)
        assert record["status"] == "failed"
        assert record["error"] == "insufficient reserve"


class TestBridgeDepositDb:
    """Smoke tests for deposit helpers to ensure DB round-trip works."""

    def test_deposit_insert_and_status_update(self, bridge_db):
        deposit_id = insert_deposit(
            tx_hash="0xdeposit" * 5,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )

        record = get_deposit_by_id(deposit_id)
        assert record is not None
        assert record["status"] == "pending"

        ok = update_deposit_status(deposit_id, "completed")
        assert ok

        record = get_deposit_by_id(deposit_id)
        assert record["status"] == "completed"

    def test_update_deposit_status_rejects_unknown_vocab(self, bridge_db):
        """#1795: the status column has one canonical vocabulary — a typo'd
        status must raise, not silently park the row outside every
        worklist."""
        deposit_id = insert_deposit(
            tx_hash="0xvocab" + "9" * 59,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )
        for bad in ("completedd", "done", "", "PENDING", "settled"):
            with pytest.raises(ValueError, match="unknown deposit status"):
                update_deposit_status(deposit_id, bad)
        # Row untouched by the rejected writes.
        record = get_deposit_by_id(deposit_id)
        assert record["status"] == "pending"
        # Canonical vocabulary still writes.
        assert update_deposit_status(deposit_id, "exchange_prepay")
        assert get_deposit_by_id(deposit_id)["status"] == "exchange_prepay"

    def test_wallet_vocab_rejects_monitor_only_statuses(self, bridge_db):
        """#1919: eth_deposits is shared with aitbc-bridge-monitor — its
        BridgeDepositStatus adds processing/pending_retry/submitted/
        written_off/funding. The wallet write path must reject them too:
        a wallet-side write of a monitor state would strand the row
        outside the wallet vocabulary just as surely as a typo."""
        from wallet_app.bridge.bridge_db import _ETH_DEPOSIT_STATUSES

        assert _ETH_DEPOSIT_STATUSES == frozenset(
            {
                "pending",
                "verified",
                "minting",
                "completed",
                "exchange_prepay",
                "exchange_prepay_posting",  # #5020: the settlement scan's claim token
                "exchange_credited",  # #5020: terminal — the credit landed exchange-side
                "rejected",
                "failed",
            }
        )
        deposit_id = insert_deposit(
            tx_hash="0xmonvocab" + "1" * 55,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )
        for monitor_status in ("processing", "pending_retry", "submitted", "written_off", "funding"):
            with pytest.raises(ValueError, match="unknown deposit status"):
                update_deposit_status(deposit_id, monitor_status)
        assert get_deposit_by_id(deposit_id)["status"] == "pending"

    def test_update_deposit_status_cas_blocks_stale_writer(self, bridge_db):
        """#1796: expected_statuses makes the UPDATE conditional — a writer
        holding a stale read cannot overwrite a state that already moved."""
        deposit_id = insert_deposit(
            tx_hash="0xcas" + "7" * 61,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )
        assert update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
        assert update_deposit_status(deposit_id, "completed", expected_statuses={"verified"})
        # Stale writer still thinks the row is 'pending' — must not land.
        assert not update_deposit_status(deposit_id, "verified", expected_statuses={"pending"})
        # Wrong-source write also refused; matching source still works.
        assert not update_deposit_status(deposit_id, "pending", expected_statuses={"verified"})
        assert update_deposit_status(deposit_id, "failed", expected_statuses={"completed"})
        assert get_deposit_by_id(deposit_id)["status"] == "failed"

    def test_update_deposit_tx_hash_cas(self, bridge_db):
        deposit_id = insert_deposit(
            tx_hash="0xtxhash" + "5" * 57,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )
        assert update_deposit_status(deposit_id, "verified")
        # Not yet completed — the hash stamp must not land.
        assert not update_deposit_tx_hash(deposit_id, "0xaittx", expected_statuses={"completed"})
        assert update_deposit_status(deposit_id, "completed")
        assert update_deposit_tx_hash(deposit_id, "0xaittx", expected_statuses={"completed"})
        assert get_deposit_by_id(deposit_id)["ait_tx_hash"] == "0xaittx"

    def test_get_deposits_by_recipient_filters(self, bridge_db):
        insert_deposit(
            tx_hash="0xaaa" * 21,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0x1111111111111111111111111111111111111111",
        )
        insert_deposit(
            tx_hash="0xbbb" * 21,
            from_address="0x8888888888888888888888888888888888888888",
            amount_eth=Decimal("0.02"),
            amount_ait=Decimal("200"),
            recipient="0x2222222222222222222222222222222222222222",
        )

        rows = get_deposits_by_recipient("0x1111111111111111111111111111111111111111")
        assert len(rows) == 1
        assert rows[0]["tx_hash"] == "0xaaa" * 21

    def test_get_deposits_by_recipient_case_insensitive(self, bridge_db):
        insert_deposit(
            tx_hash="0xccc" * 21,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0xaAbBcCdDeEfF0011223344556677889900112233",
        )

        rows = get_deposits_by_recipient("0xaabbccddeeff0011223344556677889900112233")
        assert len(rows) == 1
        assert rows[0]["tx_hash"] == "0xccc" * 21

    def test_get_deposits_by_recipient_newest_first_and_limit(self, bridge_db):
        for i in range(3):
            insert_deposit(
                tx_hash=f"0x{i:064x}",
                from_address="0x9999999999999999999999999999999999999999",
                amount_eth=Decimal("0.01"),
                amount_ait=Decimal("100"),
                recipient="0x1111111111111111111111111111111111111111",
            )

        rows = get_deposits_by_recipient("0x1111111111111111111111111111111111111111", limit=2)
        assert len(rows) == 2
        assert rows[0]["tx_hash"] == f"0x{2:064x}"

    def test_get_deposits_by_recipient_empty(self, bridge_db):
        rows = get_deposits_by_recipient("0x1111111111111111111111111111111111111111")
        assert rows == []


class TestDepositByRecipientRoute:
    """HTTP coverage for GET /v1/bridge/deposit/by-recipient/{address}."""

    @pytest.fixture
    def client(self, bridge_db):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router

        app = FastAPI()
        app.include_router(bridge_router)
        return TestClient(app)

    def test_returns_deposits_for_recipient(self, client, bridge_db):
        insert_deposit(
            tx_hash="0xddd" * 21,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0xAaBbCcDdEeFf0011223344556677889900112233",
        )

        resp = client.get("/v1/bridge/deposit/by-recipient/0xAaBbCcDdEeFf0011223344556677889900112233")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        assert body["deposits"][0]["eth_tx_hash"] == "0xddd" * 21

    def test_lowercase_address_still_matches(self, client, bridge_db):
        insert_deposit(
            tx_hash="0xeee" * 21,
            from_address="0x9999999999999999999999999999999999999999",
            amount_eth=Decimal("0.01"),
            amount_ait=Decimal("100"),
            recipient="0xAaBbCcDdEeFf0011223344556677889900112233",
        )

        resp = client.get("/v1/bridge/deposit/by-recipient/0xaabbccddeeff0011223344556677889900112233")
        assert resp.status_code == 200
        assert resp.json()["count"] == 1

    def test_unknown_recipient_returns_empty_list(self, client, bridge_db):
        resp = client.get("/v1/bridge/deposit/by-recipient/0x1111111111111111111111111111111111111111")
        assert resp.status_code == 200
        assert resp.json() == {"deposits": [], "count": 0}

    def test_malformed_address_rejected(self, client, bridge_db):
        resp = client.get("/v1/bridge/deposit/by-recipient/not-an-address")
        assert resp.status_code == 422


class TestBridgeStatusRoute:
    """GET /v1/bridge/status must not leak credentials embedded in ETH_RPC_URL."""

    @pytest.fixture
    def client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router

        app = FastAPI()
        app.include_router(bridge_router)
        return TestClient(app)

    def test_rpc_url_masked_to_origin(self, client, monkeypatch):
        monkeypatch.setenv("ETH_RPC_URL", "https://sepolia.infura.io/v3/SECRETKEY123")
        resp = client.get("/v1/bridge/status")
        assert resp.status_code == 200
        rpc_url = resp.json()["rpc_url"]
        assert "SECRETKEY123" not in rpc_url
        assert rpc_url == "https://sepolia.infura.io"

    def test_rpc_url_with_port_and_query(self, client, monkeypatch):
        monkeypatch.setenv("ETH_RPC_URL", "https://rpc.example.net:8545/p?apikey=SECRETKEY123")
        resp = client.get("/v1/bridge/status")
        assert resp.json()["rpc_url"] == "https://rpc.example.net:8545"

    def test_rpc_url_empty_when_unset(self, client, monkeypatch):
        monkeypatch.delenv("ETH_RPC_URL", raising=False)
        resp = client.get("/v1/bridge/status")
        assert resp.json()["rpc_url"] == ""

    def test_message_reflects_enabled_state(self, client, monkeypatch):
        """#3129: the exchange page shows `message` as the outage reason — it
        must not claim 'Bridge active' while deposits are disabled."""
        monkeypatch.setenv("BRIDGE_ENABLED", "false")
        resp = client.get("/v1/bridge/status")
        assert resp.json()["enabled"] is False
        assert "disabled" in resp.json()["message"].lower()
        assert "active" not in resp.json()["message"].lower()

        monkeypatch.setenv("BRIDGE_ENABLED", "true")
        resp = client.get("/v1/bridge/status")
        assert resp.json()["enabled"] is True
        assert "disabled" not in resp.json()["message"].lower()


class TestPollRequestRoute:
    """POST /v1/bridge/poll-request — public kick for the crediting monitor."""

    @pytest.fixture
    def client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from wallet_app.bridge.bridge_routes import bridge_router

        app = FastAPI()
        app.include_router(bridge_router)
        return TestClient(app)

    def test_kick_creates_file(self, client, tmp_path, monkeypatch):
        import wallet_app.bridge.bridge_routes as br

        kick = tmp_path / "bridge_poll_kick"
        monkeypatch.setattr(br, "_BRIDGE_KICK_FILE", kick)
        monkeypatch.setattr(br, "_kick_last_by_ip", {})

        resp = client.post("/v1/bridge/poll-request")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kicked"] is True
        assert body["polls"] == 3
        assert kick.exists()

    def test_rate_limit_per_ip(self, client, tmp_path, monkeypatch):
        import wallet_app.bridge.bridge_routes as br

        kick = tmp_path / "bridge_poll_kick"
        monkeypatch.setattr(br, "_BRIDGE_KICK_FILE", kick)
        monkeypatch.setattr(br, "_kick_last_by_ip", {})

        first = client.post("/v1/bridge/poll-request")
        second = client.post("/v1/bridge/poll-request")
        assert first.json()["kicked"] is True
        assert second.json()["kicked"] is False
        assert second.json()["retry_after_seconds"] > 0

    def test_unwritable_kick_file_still_200(self, client, tmp_path, monkeypatch):
        import wallet_app.bridge.bridge_routes as br

        monkeypatch.setattr(br, "_BRIDGE_KICK_FILE", tmp_path / "missing" / "dir" / "kick")
        monkeypatch.setattr(br, "_kick_last_by_ip", {})

        resp = client.post("/v1/bridge/poll-request")
        assert resp.status_code == 200  # kick is best-effort, never fatal

    def test_stale_kick_entries_are_pruned(self, client, tmp_path, monkeypatch):
        """RATELIMIT-KEY-RETENTION-1: entries older than the cooldown are
        dropped on the next call — no revisit needed, no unbounded growth."""
        import wallet_app.bridge.bridge_routes as br

        monkeypatch.setattr(br, "_BRIDGE_KICK_FILE", tmp_path / "bridge_poll_kick")
        monkeypatch.setattr(br, "_kick_last_by_ip", {"old-ip": 0.0})

        resp = client.post("/v1/bridge/poll-request")
        assert resp.status_code == 200
        assert "old-ip" not in br._kick_last_by_ip


class TestReleaseAttempts:
    """ETH-14: operator release attempts — recorded with operator, note,
    hash/nonce and outcome; the row's retry_count tracks them."""

    def _seed(self, ait_tx_hash: str = "0xa" * 64) -> str:
        from wallet_app.bridge.bridge_db import insert_withdrawal

        return insert_withdrawal(
            ait_tx_hash=ait_tx_hash,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.001"),
        )

    def test_record_attempt_bumps_retry_count_and_lists(self, bridge_db):
        from wallet_app.bridge.bridge_db import (
            get_release_attempts,
            get_withdrawal_by_ait_tx_hash,
            record_release_attempt,
            update_release_attempt,
        )

        h = "0xa" * 64
        self._seed(h)
        first = record_release_attempt(h, resolved_by="operator", operator_note="ETH-14 retry 1")
        second = record_release_attempt(h, resolved_by="operator", operator_note="ETH-14 retry 2")
        assert first != second

        update_release_attempt(first, eth_tx_hash="0x" + "ee" * 32, release_nonce=1, outcome="sent")

        row = get_withdrawal_by_ait_tx_hash(h)
        assert row["retry_count"] == 2

        attempts = get_release_attempts(h)
        assert len(attempts) == 2
        assert attempts[0]["resolved_by"] == "operator"
        assert attempts[0]["operator_note"] == "ETH-14 retry 1"
        assert attempts[0]["eth_tx_hash"] == "0x" + "ee" * 32
        assert attempts[0]["release_nonce"] == 1
        assert attempts[0]["outcome"] == "sent"
        assert attempts[0]["resolved_at"]
        assert attempts[1]["outcome"] == "attempted"
        assert attempts[1]["eth_tx_hash"] is None

    def test_resumable_includes_releasing_retry_not_needs_review_release(self, bridge_db):
        from wallet_app.bridge.bridge_db import (
            get_resumable_withdrawals,
            update_withdrawal_status,
        )

        self._seed("0xa" * 64)
        self._seed("0xb" * 64)
        self._seed("0xc" * 64)
        update_withdrawal_status("0xa" * 64, "releasing_retry", eth_tx_hash="0x" + "ee" * 32, release_nonce=1)
        update_withdrawal_status("0xb" * 64, "needs_review_release")
        update_withdrawal_status("0xc" * 64, "needs_review")

        resumable = {r["ait_tx_hash"] for r in get_resumable_withdrawals()}
        assert "0xa" * 64 in resumable
        assert "0xc" * 64 in resumable
        assert "0xb" * 64 not in resumable  # parked — operator-only

    def test_pending_includes_retry_statuses(self, bridge_db):
        """retry/parked rows still hold their amount_eth against the reserve."""
        from wallet_app.bridge.bridge_db import (
            get_pending_withdrawals,
            update_withdrawal_status,
        )

        self._seed("0xa" * 64)
        self._seed("0xb" * 64)
        update_withdrawal_status("0xa" * 64, "releasing_retry")
        update_withdrawal_status("0xb" * 64, "needs_review_release")

        pending = {r["ait_tx_hash"] for r in get_pending_withdrawals()}
        assert "0xa" * 64 in pending
        assert "0xb" * 64 in pending


class TestDepositAddressColumn:
    """B13: eth_deposits.deposit_address records the receiving wallet."""

    def test_column_exists_after_init(self, bridge_db):
        import sqlite3

        conn = sqlite3.connect(bridge_db)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(eth_deposits)")}
        conn.close()
        assert "deposit_address" in columns

    def test_insert_deposit_records_address(self, bridge_db):
        deposit_id = insert_deposit(
            "0x" + "cd" * 32,
            "0x1111111111111111111111111111111111111111",
            Decimal("0.01"),
            Decimal("1"),
            deposit_address="0x310dcE00270D0aC10CAccfBD636Ff07BD5648781",
        )
        import sqlite3

        conn = sqlite3.connect(bridge_db)
        (addr,) = conn.execute("SELECT deposit_address FROM eth_deposits WHERE id = ?", (deposit_id,)).fetchone()
        conn.close()
        assert addr == "0x310dcE00270D0aC10CAccfBD636Ff07BD5648781"

    def test_migration_idempotent_and_default_preserves_rows(self, tmp_path):
        """A pre-column DB migrates forward: column added, existing rows keep
        NULL (reported 'address unknown'), and init_db runs cleanly twice."""
        import sqlite3

        from wallet_app.bridge.bridge_db import init_db

        db_path = tmp_path / "old.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE eth_deposits (id TEXT PRIMARY KEY, tx_hash TEXT UNIQUE NOT NULL, "
            "from_address TEXT NOT NULL, amount_eth NUMERIC NOT NULL, amount_ait NUMERIC NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending')"
        )
        conn.execute("INSERT INTO eth_deposits VALUES ('d0','0x01','0xabc','0.05','0','completed')")
        conn.commit()
        conn.close()

        with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
            init_db()
            init_db()  # idempotent

        conn = sqlite3.connect(db_path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(eth_deposits)")}
        (addr,) = conn.execute("SELECT deposit_address FROM eth_deposits WHERE id = 'd0'").fetchone()
        conn.close()
        assert "deposit_address" in columns
        assert addr is None  # pre-existing row keeps NULL — 'address unknown'


class TestDepositTxHashNormalization:
    """Issue #668: the wallet-side deposit monitor writes tx_hash from the
    RPC JSON hash (0x-prefixed) while aitbc-bridge-monitor writes web3's
    bare tx.hash.hex() — both spellings must land on one key or the UNIQUE
    dedupe fails and a double-enabled second monitor pays the deposit
    again."""

    def test_insert_deposit_canonicalizes_tx_hash(self, bridge_db):
        from wallet_app.bridge.bridge_db import get_deposit_by_tx_hash

        insert_deposit("0xAbCd05", "0xfrom", Decimal("1"), Decimal("0"))
        row = get_deposit_by_tx_hash("0xabcd05")
        assert row is not None
        assert row["tx_hash"] == "0xabcd05"

    def test_duplicate_deposit_across_spellings_rejected(self, bridge_db):
        insert_deposit("0xbeef06", "0xfrom", Decimal("1"), Decimal("0"))
        with pytest.raises(ValueError):
            insert_deposit("BEEF06", "0xfrom", Decimal("1"), Decimal("0"))

    def test_get_deposit_by_tx_hash_matches_legacy_spelling(self, bridge_db, tmp_path):
        """Rows stored by the other writer (bare or mixed-case) are found."""
        import sqlite3

        conn = sqlite3.connect(bridge_db)
        conn.execute(
            "INSERT INTO eth_deposits (id, tx_hash, from_address, amount_eth, amount_ait, status) "
            "VALUES ('d-bare', 'cafe07', '0xf', '1', '0', 'pending'), "
            "('d-mixed', '0xDeAd08', '0xf', '1', '0', 'pending')"
        )
        conn.commit()
        conn.close()

        from wallet_app.bridge.bridge_db import get_deposit_by_tx_hash

        for spelling in ("cafe07", "0xcafe07", "0xCAFE07"):
            assert get_deposit_by_tx_hash(spelling)["id"] == "d-bare"
        for spelling in ("dead08", "0xdead08", "0xDEAD08"):
            assert get_deposit_by_tx_hash(spelling)["id"] == "d-mixed"
