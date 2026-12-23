"""Pins for #3342 — withdraw-lane outcome labels, CAS honesty, gas-plan
reuse, wider withdrawal ids, and DB connection hygiene.

- ``_resolve_release_failure`` / ``_price_record_and_release`` must report
  the outcome the row actually reached (refunded / needs_review / …),
  never a blanket 'released'.
- ``withdraw_admin`` mark-review and ``_await_retry_outcome`` must not
  print success when the CAS write lost.
- ``_release_eth_for_withdrawal`` honours a caller-supplied gas plan
  (the admin retry signs the plan it printed).
- ``insert_withdrawal`` ids are full-uuid width and PK collisions are
  named correctly.
- DB helpers close their connection on error (try/finally).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    get_withdrawal_by_ait_tx_hash,
    init_db,
    insert_withdrawal,
    update_withdrawal_status,
)

TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
AIT_HASH = "0xa" * 64


@pytest.fixture
def monitor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Same shape as test_bridge_withdraw_monitor.monitor_env."""
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("BRIDGE_ADMIN_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:0")

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        from wallet_app.bridge import bridge_withdraw_monitor as monitor

        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "ETH_WITHDRAW_GAS", "100000")
        yield monitor


def _seed_release_row(monitor_env, ait_tx_hash: str = AIT_HASH, status: str = "releasing") -> None:
    insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address="0x2222222222222222222222222222222222222222",
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=Decimal("0.001"),
    )
    update_withdrawal_status(
        ait_tx_hash,
        status,
        eth_tx_hash="0x" + "cd" * 32,
        release_nonce=3,
    )


class TestResolveReleaseFailureLabels:
    """#3342a: the resolver reports the row's real outcome."""

    @pytest.mark.asyncio
    async def test_not_sent_refund_reports_refunded(self, monitor_env, monkeypatch):
        _seed_release_row(monitor_env)

        async def _verify(h):
            return "not_sent"

        async def _refund(h, user, gross, reason, *, expected_statuses=None):
            update_withdrawal_status(h, "refunded", refund_tx_hash="0x" + "ef" * 32, expected_statuses=expected_statuses)

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(monitor_env, "_refund_withdrawal", _refund)

        label = await monitor_env._resolve_release_failure(AIT_HASH, "0x1", Decimal("10"), RuntimeError("boom"))
        assert label == "refunded"
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "refunded"

    @pytest.mark.asyncio
    async def test_unknown_reports_needs_review(self, monitor_env, monkeypatch):
        _seed_release_row(monitor_env)

        async def _verify(h):
            return "unknown"

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)

        label = await monitor_env._resolve_release_failure(AIT_HASH, "0x1", Decimal("10"), RuntimeError("boom"))
        assert label == "needs_review"
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "needs_review"

    @pytest.mark.asyncio
    async def test_sent_reports_released(self, monitor_env, monkeypatch):
        _seed_release_row(monitor_env)

        async def _verify(h):
            return "sent"

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(monitor_env, "_STATUS_PERSIST_DELAYS", (0, 0))

        label = await monitor_env._resolve_release_failure(AIT_HASH, "0x1", Decimal("10"), RuntimeError("boom"))
        assert label == "released"
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "completed"

    @pytest.mark.asyncio
    async def test_cas_loss_reports_unresolved(self, monitor_env, monkeypatch):
        _seed_release_row(monitor_env)

        async def _verify(h):
            return "unknown"

        def _cas_lost(*a, **k):
            return False

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(monitor_env, "update_withdrawal_status", _cas_lost)

        label = await monitor_env._resolve_release_failure(AIT_HASH, "0x1", Decimal("10"), RuntimeError("boom"))
        assert label == "unresolved"
        # The row was never flipped — it stays 'releasing' for the resume pass.
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "releasing"


class TestPriceRecordOutcome:
    """#3342a: _price_record_and_release propagates the resolver's label —
    the auditor's repro shape (row refunded, summary said 'released')."""

    @pytest.mark.asyncio
    async def test_release_failure_returns_refunded_not_released(self, monitor_env, monkeypatch):
        async def _estimate(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": Decimal("9.95")}

        async def _release_fails(*a, **k):
            raise RuntimeError("post-broadcast DB fault")

        async def _verify(h):
            return "not_sent"

        async def _refund(h, user, gross, reason, *, expected_statuses=None):
            update_withdrawal_status(h, "refunded", refund_tx_hash="0x" + "ef" * 32, expected_statuses=expected_statuses)

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _estimate)
        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release_fails)
        monkeypatch.setattr(monitor_env, "_withdrawal_release_intent_recorded", lambda h: True)
        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(monitor_env, "_refund_withdrawal", _refund)

        outcome = await monitor_env._price_record_and_release(
            ait_tx_hash=AIT_HASH,
            sender="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            gross_ait=Decimal("10"),
            block_height=100,
            block_hash="0x" + "aa" * 32,
        )
        assert outcome == "refunded"
        assert outcome != "released"
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "refunded"


class TestAdminCasHonesty:
    """#3342b: admin commands must not claim a write that lost its CAS."""

    def test_mark_review_reports_cas_loss(self, monitor_env, monkeypatch, capsys):
        import wallet_app.bridge.bridge_db as db
        import wallet_app.bridge.withdraw_admin as admin

        _seed_release_row(monitor_env, status="needs_review_release")

        async def _proofs(wdm, row, verify_rpc):
            return {"ok": True}

        monkeypatch.setattr(admin, "_gather_proofs", _proofs)
        monkeypatch.setattr(admin, "_proofs_allow_retry", lambda v: True)
        monkeypatch.setattr(admin, "_print_verdicts", lambda v: None)
        monkeypatch.setattr(admin, "_print_row", lambda row: None)
        # Force the CAS to lose: another writer owns the row now.
        monkeypatch.setattr(db, "update_withdrawal_status", lambda *a, **k: False)

        args = SimpleNamespace(ait_tx_hash=AIT_HASH, note="refund path", confirm=True, verify_rpc=None, operator="tester")
        import asyncio

        rc = asyncio.run(admin._cmd_mark_review(monitor_env, db, args))
        out = capsys.readouterr().out
        assert rc == 1
        assert "lost CAS" in out
        assert "row → needs_review" not in out

    def test_mark_review_success_still_reports(self, monitor_env, monkeypatch, capsys):
        import wallet_app.bridge.bridge_db as db
        import wallet_app.bridge.withdraw_admin as admin

        _seed_release_row(monitor_env, status="needs_review_release")

        async def _proofs(wdm, row, verify_rpc):
            return {"ok": True}

        monkeypatch.setattr(admin, "_gather_proofs", _proofs)
        monkeypatch.setattr(admin, "_proofs_allow_retry", lambda v: True)
        monkeypatch.setattr(admin, "_print_verdicts", lambda v: None)
        monkeypatch.setattr(admin, "_print_row", lambda row: None)

        args = SimpleNamespace(ait_tx_hash=AIT_HASH, note="refund path", confirm=True, verify_rpc=None, operator="tester")
        import asyncio

        rc = asyncio.run(admin._cmd_mark_review(monitor_env, db, args))
        out = capsys.readouterr().out
        assert rc == 0
        assert "row → needs_review" in out
        assert get_withdrawal_by_ait_tx_hash(AIT_HASH)["status"] == "needs_review"

    @pytest.mark.asyncio
    async def test_await_retry_outcome_completed_cas_loss(self, monitor_env, monkeypatch, capsys):
        import wallet_app.bridge.bridge_db as db
        import wallet_app.bridge.withdraw_admin as admin

        _seed_release_row(monitor_env, status="releasing_retry")
        row = get_withdrawal_by_ait_tx_hash(AIT_HASH)

        async def _verify(h):
            return "sent"

        async def _completed_cas_lost(*a, **k):
            return False

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(monitor_env, "_update_status_with_retry", _completed_cas_lost)
        monkeypatch.setattr(admin, "_RETRY_OUTCOME_WAIT_SECONDS", 0)
        monkeypatch.setattr(admin, "_RETRY_OUTCOME_POLL_SECONDS", 0)

        rc = await admin._await_retry_outcome(monitor_env, db, row, "0x" + "ee" * 32, 9, 1)
        out = capsys.readouterr().out
        assert rc == 0
        assert "lost CAS" in out
        assert "completed — receipt verified" not in out

    @pytest.mark.asyncio
    async def test_await_retry_outcome_not_sent_cas_loss(self, monitor_env, monkeypatch, capsys):
        import wallet_app.bridge.bridge_db as db
        import wallet_app.bridge.withdraw_admin as admin

        _seed_release_row(monitor_env, status="releasing_retry")
        row = get_withdrawal_by_ait_tx_hash(AIT_HASH)

        async def _verify(h):
            return "not_sent"

        monkeypatch.setattr(monitor_env, "_verify_release_outcome", _verify)
        monkeypatch.setattr(db, "update_withdrawal_status", lambda *a, **k: False)
        monkeypatch.setattr(admin, "_RETRY_OUTCOME_WAIT_SECONDS", 0)
        monkeypatch.setattr(admin, "_RETRY_OUTCOME_POLL_SECONDS", 0)

        rc = await admin._await_retry_outcome(monitor_env, db, row, "0x" + "ee" * 32, 9, 1)
        out = capsys.readouterr().out
        assert rc == 1
        assert "lost CAS" in out
        assert "parked at needs_review_release" not in out


class TestGasPlanReuse:
    """#3342b: a caller-supplied gas plan is signed, not re-priced."""

    @pytest.mark.asyncio
    async def test_supplied_gas_plan_skips_rpc_pricing(self, monitor_env, monkeypatch):
        _seed_release_row(monitor_env, status="pending")

        async def _boom(*a, **k):
            raise AssertionError("gas price must not be re-fetched")

        async def _nonce(address):
            return 11

        async def _broadcast(raw):
            return "0x" + "ab" * 32

        captured = {}

        def _sign(account, to, amount, nonce, gas_price, gas_limit):
            captured["gas_price"] = gas_price
            captured["gas_limit"] = gas_limit
            return "0xraw", "0x" + "ab" * 32

        monkeypatch.setattr(monitor_env, "_eth_gas_price", _boom)
        monkeypatch.setattr(monitor_env, "_release_gas_limit", _boom)
        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
        monkeypatch.setattr(monitor_env, "_sign_release_tx", _sign)
        monkeypatch.setattr(monitor_env, "_eth_balance", lambda a: _coro(Decimal("1.0")))
        monkeypatch.setattr(
            monitor_env,
            "_pending_eth_reserve",
            lambda **k: Decimal("0"),
        )

        # #5092: the first-release restore scan executes honestly against a
        # legitimately clean eth chain — no payment exists in this test, so
        # empty blocks are the chain truth, not a stub-out of the scan.
        async def _clean_eth_rpc(method: str, params: list):
            if method == "eth_blockNumber":
                return hex(500)
            if method == "eth_getBlockByNumber":
                num = int(params[0], 16)
                # deterministic 12s-apart timestamps, dense enough that the
                # scan's time-bounded walk terminates at the horizon
                return {"timestamp": hex(1_700_000_000 + num * 12), "transactions": []}
            if method == "eth_getTransactionReceipt":
                return None
            raise AssertionError(f"unexpected eth_rpc call {method}")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _clean_eth_rpc)

        tx_hash = await monitor_env._release_eth_for_withdrawal(
            "withdrawal_x",
            AIT_HASH,
            "0x2222222222222222222222222222222222222222",
            Decimal("0.001"),
            nonce=11,
            gas_limit=21000,
            gas_price=2_000_000_000,
            expected_statuses={"pending"},
        )
        assert tx_hash == "0x" + "ab" * 32
        assert captured == {"gas_price": 2_000_000_000, "gas_limit": 21000}


async def _coro(value):
    return value


class TestWithdrawalIdAndCollisions:
    """#3342e: full-width ids; honest collision errors."""

    def test_id_is_full_uuid_width(self, monitor_env):
        wid = insert_withdrawal(
            ait_tx_hash="0xb" * 64,
            from_address="0x1",
            eth_address="0x2",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0.1"),
        )
        suffix = wid.rsplit("_", 1)[1]
        assert len(suffix) == 32
        assert all(c in "0123456789abcdef" for c in suffix)

    def test_ait_tx_hash_collision_names_the_hash(self, monitor_env):
        insert_withdrawal(
            ait_tx_hash="0xc" * 64,
            from_address="0x1",
            eth_address="0x2",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0.1"),
        )
        with pytest.raises(ValueError, match="ait_tx_hash"):
            insert_withdrawal(
                ait_tx_hash="0xc" * 64,
                from_address="0x1",
                eth_address="0x2",
                amount_ait=Decimal("1"),
                fee_ait=Decimal("0"),
                net_ait=Decimal("1"),
                amount_eth=Decimal("0.1"),
            )

    def test_id_collision_names_the_id(self, monitor_env, monkeypatch):
        fixed = SimpleNamespace(hex="ab" * 16)
        monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
        insert_withdrawal(
            ait_tx_hash="0xd" * 64,
            from_address="0x1",
            eth_address="0x2",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0.1"),
        )
        with pytest.raises(ValueError, match="id collision"):
            insert_withdrawal(
                ait_tx_hash="0xe" * 64,
                from_address="0x1",
                eth_address="0x2",
                amount_ait=Decimal("1"),
                fee_ait=Decimal("0"),
                net_ait=Decimal("1"),
                amount_eth=Decimal("0.1"),
            )


class _ExplodingCursor:
    rowcount = 0

    def execute(self, *a, **k):
        raise RuntimeError("boom")

    def fetchone(self):
        raise RuntimeError("boom")

    def fetchall(self):
        raise RuntimeError("boom")


class _ExplodingConn:
    def __init__(self, real):
        self._real = real
        self.closed = False

    def cursor(self):
        return _ExplodingCursor()

    def commit(self):
        return self._real.commit()

    def close(self):
        self.closed = True
        return self._real.close()


class TestConnectionHygiene:
    """#3342f: DB helpers close the connection even when a query fails."""

    def _patched_connect(self, monkeypatch):
        import wallet_app.bridge.bridge_db_withdrawals as wdb

        real_connect = wdb._connect_db
        holder = {}

        def _connect():
            conn = _ExplodingConn(real_connect())
            holder["conn"] = conn
            return conn

        monkeypatch.setattr(wdb, "_connect_db", _connect)
        return holder

    def test_getter_closes_on_error(self, monitor_env, monkeypatch):
        import wallet_app.bridge.bridge_db_withdrawals as wdb

        holder = self._patched_connect(monkeypatch)
        with pytest.raises(RuntimeError, match="boom"):
            wdb.get_withdrawal_by_ait_tx_hash(AIT_HASH)
        assert holder["conn"].closed

    def test_writer_closes_on_error(self, monitor_env, monkeypatch):
        import wallet_app.bridge.bridge_db_withdrawals as wdb

        holder = self._patched_connect(monkeypatch)
        with pytest.raises(RuntimeError, match="boom"):
            wdb.update_withdrawal_status(AIT_HASH, "completed")
        assert holder["conn"].closed

    def test_list_getter_closes_on_error(self, monitor_env, monkeypatch):
        import wallet_app.bridge.bridge_db_withdrawals as wdb

        holder = self._patched_connect(monkeypatch)
        with pytest.raises(RuntimeError, match="boom"):
            wdb.get_pending_withdrawals()
        assert holder["conn"].closed
