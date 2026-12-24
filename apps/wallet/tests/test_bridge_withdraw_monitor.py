"""Tests for the AIT->ETH withdrawal monitor.

Covers:
- reserve guard in _release_eth_for_withdrawal
- ETH-14: broadcast leaves the row 'releasing'; only a verified receipt
  may complete it (resume pass), never the broadcast echo
- _release_gas_limit: estimate x margin, floor, cap, fail-closed, override
- release failure with insufficient reserve
- _refund_withdrawal submits a refund transfer and updates the record
- refund failure marks the record failed
- _pending_eth_reserve sums pending/insufficient-reserve withdrawals
- ETH-14: releasing_retry rows park at needs_review_release on proven
  failure and are never auto-refunded
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from decimal import Decimal as _Decimal


def _assert_decimal_close(actual, expected, tol=_Decimal("1e-15")):
    assert abs(actual - expected) < tol, f"{actual} != {expected} (within {tol})"


from wallet_app.bridge.bridge_db import (
    init_db,
    insert_withdrawal,
    get_withdrawal_by_ait_tx_hash,
)

# Deterministic test key/address. Must be the bridge wallet in the environment.
TEST_ETH_PRIVATE_KEY = "0x" + "11" * 32
TEST_ETH_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"


@pytest.fixture(autouse=True)
def _clean_first_release_scan(monkeypatch):
    """#5092 seam: the first-release restore scan executes inside every
    automatic release drive. The pins in this file target orthogonal
    behavior (reserve guards, nonce/gas mechanics, drain flows) — a
    clean-chain gate stub keeps their harnesses exact. The gate's own
    behavior is pinned decisively in test_restore_first_release_5092.py,
    including fail-closed and hold directions."""

    async def _clean(ait_tx_hash, eth_address, amount_eth):
        return None

    from wallet_app.bridge import bridge_release_gate

    monkeypatch.setattr(bridge_release_gate, "_first_release_restore_gate", _clean)


@pytest.fixture(autouse=True)
def _clean_chain_refund_scan(monkeypatch):
    """#5092 seam: the restore-scan gate executes inside every automatic
    refund drive. The pins in this file target orthogonal behavior
    (release/refund flow mechanics) — a clean-chain scan stub keeps their
    harnesses exact. The scan's own behavior is pinned decisively in
    test_restore_double_refund_5092.py, including fail-closed directions.

    #5218: the gate now reads the mempool ahead of the sealed list — the
    same class of chain-truth scan, stubbed the same way (a proven-clear
    pool). The pool scan's own behavior — waiting blocks, unreadable
    blocks, the pool-first ordering proof, foreign reference/sender
    passes — is pinned decisively in test_refund_pool_wait_5218.py."""

    async def _clean(wdm, ait_tx_hash):
        return None

    async def _clear_pool(wdm, ait_tx_hash):
        return False

    from wallet_app.bridge import bridge_refund

    monkeypatch.setattr(bridge_refund, "_scan_sealed_refund", _clean)
    monkeypatch.setattr(bridge_refund, "_pool_refund_waiting", _clear_pool)


@pytest.fixture
def monitor_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Configure the environment for bridge_withdraw_monitor and patch DB path."""
    db_path = tmp_path / "bridge.db"
    monkeypatch.setenv("ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("BRIDGE_ADMIN_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:0")
    # #3336: release lanes are hub-only — tests play the hub role.
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")

    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        # Import after the DB path is patched; the module also reads env at import.
        from wallet_app.bridge import bridge_withdraw_monitor as monitor

        monkeypatch.setattr(monitor, "ETH_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "ETH_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_ADDRESS", TEST_ETH_ADDRESS)
        monkeypatch.setattr(monitor, "GENESIS_WALLET_PRIVATE_KEY", TEST_ETH_PRIVATE_KEY)
        # Static override so existing tests never reach eth_estimateGas;
        # gas-policy tests clear it and stub the RPC instead.
        monkeypatch.setattr(monitor, "ETH_WITHDRAW_GAS", "100000")
        yield monitor


@pytest.fixture
def seed_withdrawal(monitor_env, request):
    """Insert a withdrawal record and return its ait_tx_hash."""
    insert_withdrawal(
        ait_tx_hash="0xa" * 64,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address="0x2222222222222222222222222222222222222222",
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=Decimal("0.001"),
    )
    return "0xa" * 64


class TestPendingEthReserve:
    """_pending_eth_reserve must allocate ETH for active withdrawal requests."""

    def test_pending_reserve_sums_active_withdrawals(self, monitor_env):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
        )
        insert_withdrawal(
            ait_tx_hash="0xb" * 64,
            from_address="0x3333333333333333333333333333333333333333",
            eth_address="0x4444444444444444444444444444444444444444",
            amount_ait=Decimal("2"),
            fee_ait=Decimal("0.01"),
            net_ait=Decimal("1.99"),
            amount_eth=Decimal("0.0002"),
            status="insufficient_reserve",
        )
        insert_withdrawal(
            ait_tx_hash="0xc" * 64,
            from_address="0x5555555555555555555555555555555555555555",
            eth_address="0x6666666666666666666666666666666666666666",
            amount_ait=Decimal("3"),
            fee_ait=Decimal("0.015"),
            net_ait=Decimal("2.985"),
            amount_eth=Decimal("0.0003"),
            status="completed",
        )

        reserve = monitor_env._pending_eth_reserve()
        _assert_decimal_close(reserve, Decimal("0.0003"))

    def test_pending_reserve_excludes_completed(self, monitor_env):
        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0001"),
            status="completed",
        )
        assert monitor_env._pending_eth_reserve() == Decimal("0")


class TestReleaseEthForWithdrawal:
    """_release_eth_for_withdrawal reserve guard and success path."""

    @pytest.mark.asyncio
    async def test_release_success_with_sufficient_reserve(self, monitor_env, seed_withdrawal, monkeypatch):
        # balance 0.1 ETH, gas price 1 gwei -> gas cost 0.0001 ETH
        async def _coro(value):
            return value

        monkeypatch.setattr(
            monitor_env,
            "_eth_balance",
            lambda address: asyncio.ensure_future(_coro(Decimal("0.1"))),
        )
        monkeypatch.setattr(
            monitor_env,
            "_eth_gas_price",
            lambda: asyncio.ensure_future(_coro(1_000_000_000)),
        )

        sent = []

        async def _nonce(address):
            return 7

        async def _broadcast(raw: str) -> str:
            sent.append(raw)
            return "0xeth_release_tx"

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        eth_tx_hash = await monitor_env._release_eth_for_withdrawal(
            withdrawal_id="withdrawal_abc",
            ait_tx_hash=seed_withdrawal,
            eth_address="0x2222222222222222222222222222222222222222",
            amount_eth=Decimal("0.001"),
        )

        # The deterministic signed hash is authoritative, not the broadcast echo.
        assert eth_tx_hash.startswith("0x") and len(eth_tx_hash) == 66
        assert len(sent) == 1

        # ETH-14: broadcast alone leaves the row 'releasing' — 'completed'
        # requires a status-1 receipt at depth, proven by the resume pass.
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "releasing"
        assert record["eth_tx_hash"] == eth_tx_hash
        assert record["release_nonce"] == 7

        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
            },
        )
        result = await monitor_env._resume_unfinished_releases()
        assert result["completed"] == 1
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "completed"
        assert record["eth_tx_hash"] == eth_tx_hash

    @pytest.mark.asyncio
    async def test_release_fails_when_reserve_insufficient(self, monitor_env, seed_withdrawal, monkeypatch):
        # #3331: balance 0.002 ETH clears the payout-fraction cap (0.001 <=
        # 0.5*0.002) but required 0.0011 + min reserve 0.005 cannot be met —
        # the row parks 'insufficient_reserve' instead of raising a bare
        # RuntimeError that the caller would resolve as a release failure.
        async def _coro(value):
            return value

        monkeypatch.setattr(
            monitor_env,
            "_eth_balance",
            lambda address: asyncio.ensure_future(_coro(Decimal("0.002"))),
        )
        monkeypatch.setattr(
            monitor_env,
            "_eth_gas_price",
            lambda: asyncio.ensure_future(_coro(1_000_000_000)),
        )

        with pytest.raises(monitor_env.ReserveQueuedError):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        # #3328: a low float parks the row in 'insufficient_reserve' —
        # reserve-counted and re-driven by the pending-release drain —
        # never resolved as a release failure.
        assert record["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_release_does_not_double_count_own_row(self, monitor_env, seed_withdrawal, monkeypatch):
        """#3329: the row being released must be excluded from the reserve —
        its amount_eth is already inside `required`. Post-#3331 the gate
        also requires ETH_WITHDRAW_MIN_RESERVE headroom: balance 0.0065
        gives available 0.0065 >= required 0.0011 + reserve 0.005, while
        counting the own row drops available to 0.0055 < 0.0061."""

        async def _coro(value):
            return value

        monkeypatch.setattr(
            monitor_env,
            "_eth_balance",
            lambda address: asyncio.ensure_future(_coro(Decimal("0.0065"))),
        )
        monkeypatch.setattr(
            monitor_env,
            "_eth_gas_price",
            lambda: asyncio.ensure_future(_coro(1_000_000_000)),
        )
        # ETH_WITHDRAW_GAS=100000 -> gas 0.0001; required = 0.001 + 0.0001.
        # Without the exclude the reserve adds the row's own 0.001:
        # available = 0.0065 - 0.001 = 0.0055 < 0.0011 + 0.005 reserve -> refused.

        async def _nonce(address):
            return 7

        async def _broadcast(raw):
            return "0x" + "ee" * 32

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        eth_tx_hash = await monitor_env._release_eth_for_withdrawal(
            withdrawal_id="withdrawal_abc",
            ait_tx_hash=seed_withdrawal,
            eth_address="0x2222222222222222222222222222222222222222",
            amount_eth=Decimal("0.001"),
        )
        assert eth_tx_hash.startswith("0x") and len(eth_tx_hash) == 66
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "releasing"
        assert record["eth_tx_hash"] == eth_tx_hash

    @pytest.mark.asyncio
    async def test_reserve_guard_accounts_for_pending_withdrawals(self, monitor_env, monkeypatch):
        # Create a large pending withdrawal consuming almost all available ETH.
        insert_withdrawal(
            ait_tx_hash="0xb" * 64,
            from_address="0x3333333333333333333333333333333333333333",
            eth_address="0x4444444444444444444444444444444444444444",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.0095"),
        )

        async def _coro(value):
            return value

        # Total balance 0.01 ETH; one pending already allocates 0.0095, leaving
        # 0.0005. Required for new withdrawal is 0.001 + 0.0001 = 0.0011.
        monkeypatch.setattr(
            monitor_env,
            "_eth_balance",
            lambda address: asyncio.ensure_future(_coro(Decimal("0.01"))),
        )
        monkeypatch.setattr(
            monitor_env,
            "_eth_gas_price",
            lambda: asyncio.ensure_future(_coro(1_000_000_000)),
        )

        insert_withdrawal(
            ait_tx_hash="0xa" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0.005"),
            net_ait=Decimal("0.995"),
            amount_eth=Decimal("0.001"),
        )

        with pytest.raises(monitor_env.ReserveQueuedError):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash="0xa" * 64,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )

        record = get_withdrawal_by_ait_tx_hash("0xa" * 64)
        assert record["status"] == "insufficient_reserve"


class TestWithdrawPayoutCaps:
    """#3331: per-tx / per-day / payout-fraction caps + min-reserve enforcement
    on the permissionless withdraw lane — over-cap parks 'insufficient_reserve',
    never refunds; the pending-release drain retries."""

    def _stub_chain(self, monitor_env, monkeypatch, balance=Decimal("0.1")):
        async def _coro(value):
            return value

        monkeypatch.setattr(monitor_env, "_eth_balance", lambda a: asyncio.ensure_future(_coro(balance)))
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))

    @pytest.mark.asyncio
    async def test_per_tx_cap_parks_row(self, monitor_env, seed_withdrawal, monkeypatch):
        self._stub_chain(monitor_env, monkeypatch)
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("0.0005"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_PAYOUT_FRACTION", Decimal("1"))

        with pytest.raises(monitor_env.ReserveQueuedError, match="MAX_ETH_PER_TX"):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_daily_cap_parks_row(self, monitor_env, seed_withdrawal, monkeypatch):
        self._stub_chain(monitor_env, monkeypatch)
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("0.0015"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_PAYOUT_FRACTION", Decimal("1"))
        monkeypatch.setattr(
            monitor_env,
            "get_withdrawal_eth_committed_since",
            lambda since: Decimal("0.001"),
        )

        with pytest.raises(monitor_env.ReserveQueuedError, match="MAX_ETH_PER_DAY"):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_fraction_cap_parks_row(self, monitor_env, seed_withdrawal, monkeypatch):
        # balance 0.0015 -> fraction cap 0.00075 < amount 0.001
        self._stub_chain(monitor_env, monkeypatch, balance=Decimal("0.0015"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("10"))

        with pytest.raises(monitor_env.ReserveQueuedError, match="PAYOUT_FRACTION"):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_fraction_cap_binds_available_not_gross(self, monitor_env, seed_withdrawal, monkeypatch):
        """#4397: with a non-zero pending reserve the fraction cap must bind on
        available float — a release sized between the gross and available caps
        parks instead of claiming already-committed float."""
        # balance 0.02; another pending withdrawal reserves 0.012 → available 0.008.
        # fraction 0.5 → gross cap 0.01 (0.0045 passes), available cap 0.004 (fails).
        insert_withdrawal(
            ait_tx_hash="0xe" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.012"),
        )
        self._stub_chain(monitor_env, monkeypatch, balance=Decimal("0.02"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_PAYOUT_FRACTION", Decimal("0.5"))

        with pytest.raises(monitor_env.ReserveQueuedError, match="PAYOUT_FRACTION"):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.0045"),
            )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_daily_cap_rechecked_inside_flock(self, monitor_env, seed_withdrawal, monkeypatch):
        """#4397: the daily-cap committed sum is re-read inside the release
        flock — a commit landing between the pre-check and the lock must
        still park the row before anything is signed."""
        self._stub_chain(monitor_env, monkeypatch)
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("10"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("0.0015"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_PAYOUT_FRACTION", Decimal("1"))
        # First read (pre-flock gate) sees headroom; the in-flock re-read sees
        # a concurrent release already committed — the row must park.
        reads = iter([Decimal("0"), Decimal("0.001")])
        monkeypatch.setattr(monitor_env, "get_withdrawal_eth_committed_since", lambda since: next(reads))

        async def _no_sign(*a, **kw):
            raise AssertionError("signing reached despite in-flock daily-cap breach")

        monkeypatch.setattr(monitor_env, "_eth_nonce", _no_sign)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _no_sign)

        with pytest.raises(monitor_env.ReserveQueuedError, match="MAX_ETH_PER_DAY"):
            await monitor_env._release_eth_for_withdrawal(
                withdrawal_id="withdrawal_abc",
                ait_tx_hash=seed_withdrawal,
                eth_address="0x2222222222222222222222222222222222222222",
                amount_eth=Decimal("0.001"),
            )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "insufficient_reserve"

    @pytest.mark.asyncio
    async def test_parked_row_released_by_drain_when_window_clears(self, monitor_env, monkeypatch):
        insert_withdrawal(
            ait_tx_hash="0xc" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.001"),
            status="insufficient_reserve",
        )
        self._stub_chain(monitor_env, monkeypatch)

        sent = []

        async def _nonce(address):
            return 3

        async def _broadcast(raw: str) -> str:
            sent.append(raw)
            return "0xeth_release_tx"

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        drained = await monitor_env._drain_pending_releases()
        assert drained["released"] == 1
        assert len(sent) == 1
        record = get_withdrawal_by_ait_tx_hash("0xc" * 64)
        assert record["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_parked_row_stays_queued_while_cap_held(self, monitor_env, monkeypatch):
        insert_withdrawal(
            ait_tx_hash="0xd" * 64,
            from_address="0x1111111111111111111111111111111111111111",
            eth_address="0x2222222222222222222222222222222222222222",
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.001"),
            status="insufficient_reserve",
        )
        self._stub_chain(monitor_env, monkeypatch)
        # #4234: the per-tx cap is permanent — over-cap rows now auto-refund
        # in the drain. This test pins the RECOVERABLE cap: hold the row
        # under the per-tx ceiling but over the day cap, which re-drives.
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_TX", Decimal("0.01"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_ETH_PER_DAY", Decimal("0.0005"))
        monkeypatch.setattr(monitor_env, "WITHDRAW_MAX_PAYOUT_FRACTION", Decimal("1"))

        drained = await monitor_env._drain_pending_releases()
        assert drained["released"] == 0
        assert drained["still_waiting"] == 1
        record = get_withdrawal_by_ait_tx_hash("0xd" * 64)
        assert record["status"] == "insufficient_reserve"


class TestRefundWithdrawal:
    """_refund_withdrawal AIT refund path."""

    @pytest.mark.asyncio
    async def test_refund_success_updates_record(self, monitor_env, seed_withdrawal, monkeypatch):
        async def _submit_bridge_refund(recipient: str, amount_ait: Decimal, **kwargs) -> str:
            assert recipient == "0x1111111111111111111111111111111111111111"
            assert amount_ait == Decimal("10")
            # production-faithful: the real submit persists the intent
            # through its on_intent callback BEFORE the broadcast (#5011)
            on_intent = kwargs.get("on_intent")
            if on_intent is not None:
                on_intent("0xait_refund_tx", {"nonce": 0, "to": recipient})
            return "0xait_refund_tx"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _submit_bridge_refund)

        await monitor_env._refund_withdrawal(
            ait_tx_hash=seed_withdrawal,
            user="0x1111111111111111111111111111111111111111",
            gross_ait=Decimal("10"),
            reason="release failed",
        )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        # #5109: admission is not payment — the row is in flight, not
        # 'refunded'; the status is earned by the seal in a later pass.
        assert record["status"] != "refunded"
        assert record["refund_tx_hash"] == "0xait_refund_tx"

    @pytest.mark.asyncio
    async def test_refund_failure_marks_record_failed(self, monitor_env, seed_withdrawal, monkeypatch):
        """#5067 rewrote this pin's original expectation ("a refund error
        marks the record failed"): that write was exactly the audit's hole —
        nothing was signed, yet the status flip parked the row out of every
        automatic pass. The new contract: the status is left as it is (the
        pass that owes the row re-selects it next poll), and the error still
        lands on the row for observability."""

        async def _submit_bridge_refund(recipient: str, amount_ait: Decimal, **kwargs) -> str:
            raise RuntimeError("refund transaction rejected")

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _submit_bridge_refund)

        await monitor_env._refund_withdrawal(
            ait_tx_hash=seed_withdrawal,
            user="0x1111111111111111111111111111111111111111",
            gross_ait=Decimal("10"),
            reason="release failed",
        )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "pending"
        assert record["refund_tx_hash"] is None
        assert "refund transaction rejected" in record["error"]


class _FakeHttpResp:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload if payload is not None else {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "http://chain.test/rpc/transaction"),
                response=httpx.Response(self.status_code, json=self._payload),
            )

    def json(self):
        return self._payload


class _FakeHttpClient:
    """Scripted stand-in for httpx.AsyncClient used by the refund nonce path."""

    instances: list[_FakeHttpClient] = []

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        _FakeHttpClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None):
        self.calls.append(("GET", url, params))
        for (method, match), response in self.routes.items():
            if method == "GET" and match in url:
                if callable(response):
                    return response(params)
                return response
        raise AssertionError(f"unexpected GET {url}")

    async def post(self, url, json=None):
        self.calls.append(("POST", url, json))
        for (method, match), response in self.routes.items():
            if method == "POST" and match in url:
                if callable(response):
                    return response(json)
                return response
        raise AssertionError(f"unexpected POST {url}")


class TestRefundNonceFloor:
    """#2917/AUDIT-MONEY-68: refund nonces must be pending-aware — the sealed
    account nonce alone made back-to-back refunds collide on (sender,nonce)."""

    @pytest.mark.asyncio
    async def test_nonce_raises_above_pending(self, monitor_env, monkeypatch):
        """#5241 re-pin: #5136 moved the pick to first-free-nonce semantics —
        fill the lowest hole at or above the sealed nonce. The scenario is
        re-shaped so it still proves what the #2917 pin existed for: the pick
        is pending-aware. Sealed 5 with a pending occupant AT 5 — the
        pre-#2917 sealed-only degrade would re-sign 5 and collide; first-free
        skips 5 and fills the hole at 6 before the higher waiting nonce 7.
        (The pre-#5241 shape — pending only above the sealed slot — expects
        max+1 = 8, which #5136 deliberately retired: a hole at the sealed
        slot itself is signable immediately.)"""
        sender = monitor_env.GENESIS_WALLET_ADDRESS
        routes = {
            ("GET", "/rpc/account/"): _FakeHttpResp({"nonce": 5}),
            ("GET", "/mempool"): _FakeHttpResp(
                {
                    "transactions": [
                        {"from": sender, "nonce": 7},
                        {"from": "0x" + "99" * 20, "nonce": 40},
                        {"sender": sender.lower(), "nonce": 5},
                        {"from": sender, "nonce": "not-an-int"},
                    ]
                }
            ),
        }

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient(routes)

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")
        assert await monitor_env._refund_nonce() == 6

    @pytest.mark.asyncio
    async def test_nonce_probe_miss_degrades_to_sealed(self, monitor_env, monkeypatch):
        """A failed mempool query degrades to the sealed account nonce
        (#2917). #5211: pre-fix this test never set a chain id, so
        _refund_nonce stopped one step earlier ("chain id is not
        configured") and passed WITHOUT ever making the mempool query —
        and its result depended on the environment it ran in. Now the
        test sets the chain id itself (its neighbour's shape), the
        mempool answer is a real transport error — a timeout, the
        auditor's shape — and the vacuity guard asserts the query was
        genuinely attempted: the fallback under test is the
        probe-failure one, not the missing-chain-id one."""

        def _mempool_timeout(params):
            import httpx

            raise httpx.ConnectTimeout(
                "mempool probe timed out", request=httpx.Request("GET", "http://chain.test/rpc/mempool")
            )

        routes = {
            ("GET", "/rpc/account/"): _FakeHttpResp({"nonce": 5}),
            ("GET", "/mempool"): _mempool_timeout,
        }

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient(routes)

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")
        _FakeHttpClient.instances.clear()
        assert await monitor_env._refund_nonce() == 5
        # the vacuity guard: the mempool query was really made and really
        # failed — without it this test could silently re-vacuate through
        # the chain-id path or an earlier exit
        mempool_calls = [
            call for inst in _FakeHttpClient.instances for call in inst.calls if call[0] == "GET" and "mempool" in call[1]
        ]
        assert mempool_calls, "the mempool query must be attempted — otherwise the probe-failure fallback is not under test"

    @pytest.mark.asyncio
    async def test_submit_retries_once_on_nonce_refusal(self, monitor_env, monkeypatch):
        posts: list[dict] = []

        def _post(json_payload):
            posts.append(dict(json_payload))
            if len(posts) == 1:
                return _FakeHttpResp({"detail": "Failed to submit transaction: nonce slot already occupied"}, status_code=400)
            return _FakeHttpResp({"transaction_hash": "0x" + "ee" * 32})

        nonces = iter([5, 6])
        monkeypatch.setattr(monitor_env, "_refund_nonce", lambda: _coro_value(next(nonces)))
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")
        routes = {
            ("POST", "/rpc/transaction"): _post,
        }

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient(routes)

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)

        tx_hash = await monitor_env._submit_bridge_refund("0x" + "22" * 20, Decimal("1"))
        assert tx_hash == "0x" + "ee" * 32
        assert len(posts) == 2
        assert posts[0]["nonce"] == 5 and posts[1]["nonce"] == 6
        assert posts[0]["signature"] != posts[1]["signature"]

    @pytest.mark.asyncio
    async def test_submit_does_not_retry_non_nonce_failure(self, monitor_env, monkeypatch):
        posts: list[dict] = []

        def _post(json_payload):
            posts.append(dict(json_payload))
            return _FakeHttpResp({"detail": "insufficient balance"}, status_code=400)

        monkeypatch.setattr(monitor_env, "_refund_nonce", lambda: _coro_value(5))
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient({("POST", "/rpc/transaction"): _post})

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)

        with pytest.raises(Exception, match="insufficient balance|HTTP 400"):
            await monitor_env._submit_bridge_refund("0x" + "22" * 20, Decimal("1"))
        assert len(posts) == 1


async def _coro_value(value):
    return value


def _seed_releasing(ait_tx_hash: str, nonce: int = 7, status: str = "releasing") -> None:
    from wallet_app.bridge.bridge_db import update_withdrawal_status

    insert_withdrawal(
        ait_tx_hash=ait_tx_hash,
        from_address="0x1111111111111111111111111111111111111111",
        eth_address="0x2222222222222222222222222222222222222222",
        amount_ait=Decimal("10"),
        fee_ait=Decimal("0.05"),
        net_ait=Decimal("9.95"),
        amount_eth=Decimal("0.001"),
    )
    update_withdrawal_status(ait_tx_hash, status, eth_tx_hash="0x" + "ab" * 32, release_nonce=nonce)


def _backdate_release(ait_tx_hash: str, seconds: int) -> None:
    """Move the row's released_at (the release-intent write time) into the
    past — update_withdrawal_status always stamps now(), so age tests
    rewrite the column directly."""
    from wallet_app.bridge import bridge_db as db

    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    conn = db._connect_db()
    conn.execute("UPDATE eth_withdrawals SET released_at = ? WHERE ait_tx_hash = ?", (old, ait_tx_hash))
    conn.commit()
    conn.close()


def _patch_rpc(monitor_env, monkeypatch, responses: dict):
    async def _fake_rpc(method: str, params: list):
        return responses.get(method)

    monkeypatch.setattr(monitor_env, "_eth_rpc", _fake_rpc)


def _patch_absence_confirmed(monitor_env, monkeypatch, confirmed: bool = True):
    """#3333: stub the second-endpoint absence proof — tests that exercise
    the proven-absent refund path confirm it explicitly."""

    async def _confirm(row):
        return confirmed

    monkeypatch.setattr(monitor_env, "_confirm_release_absence", _confirm)


def _patch_release_path(monitor_env, monkeypatch, broadcast_error=None):
    async def _coro(value):
        return value

    monkeypatch.setattr(monitor_env, "_eth_balance", lambda a: asyncio.ensure_future(_coro(Decimal("0.1"))))
    monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))
    monkeypatch.setattr(monitor_env, "_eth_nonce", lambda a: asyncio.ensure_future(_coro(7)))
    monkeypatch.setattr(monitor_env, "_STATUS_PERSIST_DELAYS", (0, 0))

    if broadcast_error is not None:

        async def _broadcast(raw: str) -> str:
            raise broadcast_error

        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)


class TestDuplicateReleaseSafety:
    """ETH-9: a post-send DB failure must never cause a refund on top of
    released ETH. Releasing rows carry nonce + deterministic hash so a
    restart can prove the outcome on-chain."""

    @pytest.mark.asyncio
    async def test_completed_write_fails_once_then_retries(self, monitor_env, seed_withdrawal, monkeypatch):
        """A transient DB error on 'completed' is retried, never falls to refund.

        ETH-14: the 'completed' write lives on the verified resume path —
        the broadcast itself only leaves 'releasing'."""
        _patch_release_path(monitor_env, monkeypatch)

        async def _broadcast(raw: str) -> str:
            return "0x" + "ab" * 32

        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
            },
        )

        real_update = monitor_env.update_withdrawal_status
        calls = {"completed": 0}

        def flaky(ait_tx_hash, status, **kw):
            if status == "completed":
                calls["completed"] += 1
                if calls["completed"] == 1:
                    raise RuntimeError("db locked")
            return real_update(ait_tx_hash, status, **kw)

        monkeypatch.setattr(monitor_env, "update_withdrawal_status", flaky)

        eth_tx_hash = await monitor_env._release_eth_for_withdrawal(
            "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
        )
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "releasing"

        result = await monitor_env._resume_unfinished_releases()
        assert result["completed"] == 1
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "completed"
        assert record["eth_tx_hash"] == eth_tx_hash
        assert calls["completed"] == 2  # retried, not skipped

    @pytest.mark.asyncio
    async def test_send_then_db_failure_no_refund_resume_completes(self, monitor_env, seed_withdrawal, monkeypatch):
        """The ETH-9/ETH-14 crash: send ok, then every 'completed' write
        fails — no refund may issue; once the DB recovers a later resume
        pass completes the row."""
        _patch_release_path(monitor_env, monkeypatch)

        async def _broadcast(raw: str) -> str:
            return "0x" + "ab" * 32

        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
        # Chain proves the release landed: receipt at block 0x64, chain at
        # 0x67 -> 4 confirmations, above the default depth of 3.
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
            },
        )

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xrefund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        await monitor_env._release_eth_for_withdrawal(
            "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
        )
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "releasing"
        assert record["eth_tx_hash"].startswith("0x")
        assert record["release_nonce"] == 7

        real_update = monitor_env.update_withdrawal_status
        fail_completed = {"on": True}

        def flaky(ait_tx_hash, status, **kw):
            if status == "completed" and fail_completed["on"]:
                raise RuntimeError("db locked")
            return real_update(ait_tx_hash, status, **kw)

        monkeypatch.setattr(monitor_env, "update_withdrawal_status", flaky)

        # First resume: chain proves sent but every persist fails — the row
        # stays open, never refunded.
        first = await monitor_env._resume_unfinished_releases()
        assert first["still_open"] == 1
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "releasing"

        # Simulate restart: DB healthy again, resume completes the row.
        fail_completed["on"] = False
        result = await monitor_env._resume_unfinished_releases()
        assert result["completed"] == 1
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "completed"
        assert refunded == []

    @pytest.mark.asyncio
    async def test_broadcast_failure_refunds_after_proof(self, monitor_env, seed_withdrawal, monkeypatch):
        """Broadcast raised and the chain shows nothing sent -> refund."""
        _patch_release_path(monitor_env, monkeypatch, broadcast_error=RuntimeError("connection reset"))
        # Nothing landed: no tx, no receipt, nonce still 7 (latest == pending).
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x7",
            },
        )

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        with pytest.raises(RuntimeError, match="connection reset"):
            await monitor_env._release_eth_for_withdrawal(
                "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
            )

        # The absence grace covers young rows only — backdate past it so
        # the proven-absent refund path is what this test exercises.
        _backdate_release(seed_withdrawal, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monitor_env, monkeypatch)
        await monitor_env._resolve_release_failure(
            seed_withdrawal,
            "0x1111111111111111111111111111111111111111",
            Decimal("10"),
            RuntimeError("connection reset"),
        )
        assert len(refunded) == 1
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        # #5109: the refund is in flight — 'refunded' is earned by the seal
        assert record["status"] != "refunded"

    @pytest.mark.asyncio
    async def test_refund_failure_marks_failed_single_attempt(self, monitor_env, seed_withdrawal, monkeypatch):
        """A failed refund marks the row failed without a second refund try."""
        _patch_release_path(monitor_env, monkeypatch, broadcast_error=RuntimeError("connection reset"))
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x7",
            },
        )

        calls = []

        async def _refund(recipient, amount, **kwargs):
            calls.append((recipient, amount))
            raise RuntimeError("refund tx rejected")

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        with pytest.raises(RuntimeError):
            await monitor_env._release_eth_for_withdrawal(
                "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
            )
        _backdate_release(seed_withdrawal, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monitor_env, monkeypatch)
        await monitor_env._resolve_release_failure(
            seed_withdrawal,
            "0x1111111111111111111111111111111111111111",
            Decimal("10"),
            RuntimeError("connection reset"),
        )

        assert len(calls) == 1
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "failed"
        assert record["refund_tx_hash"] is None
        assert "refund tx rejected" in record["error"]

    @pytest.mark.asyncio
    async def test_restart_releasing_row_tx_on_chain_completes(self, monitor_env, monkeypatch):
        """Restart with a 'releasing' row whose receipt exists -> completed."""
        _seed_releasing("0x" + "cd" * 32)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
            },
        )

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        monkeypatch.setattr(monitor_env, "_STATUS_PERSIST_DELAYS", (0, 0))

        result = await monitor_env._resume_unfinished_releases()
        assert result["completed"] == 1
        assert get_withdrawal_by_ait_tx_hash("0x" + "cd" * 32)["status"] == "completed"
        assert refunded == []

    @pytest.mark.asyncio
    async def test_restart_releasing_row_no_tx_refunds(self, monitor_env, monkeypatch):
        """Restart with an old 'releasing' row that never reached chain -> refund."""
        _seed_releasing("0x" + "ef" * 32)
        # A crash-recovery row is naturally older than the absence grace —
        # absence-only 'not_sent' resolves exactly as before.
        _backdate_release("0x" + "ef" * 32, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monitor_env, monkeypatch)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x7",
            },
        )

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["failed"] == 1
        record = get_withdrawal_by_ait_tx_hash("0x" + "ef" * 32)
        # #5109: in flight, not refunded — the seal earns the status
        assert record["status"] != "refunded"
        assert len(refunded) == 1

    @pytest.mark.asyncio
    async def test_rpc_down_marks_needs_review_never_refunds(self, monitor_env, seed_withdrawal, monkeypatch):
        """Unverifiable outcome -> needs_review, never a blind refund."""
        _patch_release_path(monitor_env, monkeypatch, broadcast_error=RuntimeError("timeout"))

        async def _rpc_down(method, params):
            raise RuntimeError("rpc down")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc_down)

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        with pytest.raises(RuntimeError):
            await monitor_env._release_eth_for_withdrawal(
                "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
            )
        await monitor_env._resolve_release_failure(
            seed_withdrawal,
            "0x1111111111111111111111111111111111111111",
            Decimal("10"),
            RuntimeError("timeout"),
        )
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] == "needs_review"

    @pytest.mark.asyncio
    async def test_manual_send_consumed_nonce_needs_review_no_refund(self, monitor_env, monkeypatch):
        """ETH-9b: a manual send from the bridge wallet can consume the
        recorded nonce while the recorded release never landed. A consumed
        nonce alone must never mark sent — the row stays open for review."""
        _seed_releasing("0x" + "ab" * 32, nonce=7)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                # latest=8 > recorded nonce 7 — someone else's send took it.
                "eth_getTransactionCount": "0x8",
            },
        )
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        result = await monitor_env._resume_unfinished_releases()
        assert result["still_open"] == 1
        assert result["completed"] == 0 and result["failed"] == 0
        assert refunded == []
        # Row is neither completed nor refunded — it stays for the operator.
        assert get_withdrawal_by_ait_tx_hash("0x" + "ab" * 32)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_receipt_below_depth_unknown_then_sent(self, monitor_env, monkeypatch):
        """ETH-9b: a successful receipt below the confirmation depth is
        'unknown'; the next poll re-checks and completes once depth is met."""
        _seed_releasing("0x" + "bc" * 32, nonce=7)
        chain_head = {"block": "0x67"}  # receipt at 0x66 -> depth 2 < 3

        async def _fake_rpc(method: str, params: list):
            if method == "eth_blockNumber":
                return chain_head["block"]
            return {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x66"},
                "eth_getTransactionCount": "0x8",
            }.get(method)

        monkeypatch.setattr(monitor_env, "_eth_rpc", _fake_rpc)
        first = await monitor_env._resume_unfinished_releases()
        assert first["still_open"] == 1
        assert get_withdrawal_by_ait_tx_hash("0x" + "bc" * 32)["status"] == "releasing"
        # Chain advances: depth becomes 3 -> sent.
        chain_head["block"] = "0x68"
        second = await monitor_env._resume_unfinished_releases()
        assert second["completed"] == 1
        assert get_withdrawal_by_ait_tx_hash("0x" + "bc" * 32)["status"] == "completed"

    @pytest.mark.asyncio
    async def test_failed_receipt_not_sent_refunds_once(self, monitor_env, monkeypatch):
        """ETH-9b: a reverted release (receipt status 0) is proven not_sent —
        refund exactly once."""
        _seed_releasing("0x" + "de" * 32, nonce=7)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x0", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
                "eth_getTransactionCount": "0x8",
            },
        )
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        result = await monitor_env._resume_unfinished_releases()
        assert result["failed"] == 1
        assert len(refunded) == 1
        # #5109: in flight, not refunded — the seal earns the status
        assert get_withdrawal_by_ait_tx_hash("0x" + "de" * 32)["status"] != "refunded"

    @pytest.mark.asyncio
    async def test_missing_row_verify_unknown(self, monitor_env):
        """ETH-9b: a withdrawal row that cannot be found proves nothing."""
        outcome = await monitor_env._verify_release_outcome("0x" + "f0" * 32)
        assert outcome == "unknown"

    @pytest.mark.asyncio
    async def test_rpc_error_verify_unknown(self, monitor_env, monkeypatch):
        """ETH-9b: any RPC failure during verification is 'unknown'."""
        _seed_releasing("0x" + "a1" * 32, nonce=7)

        async def _rpc_down(method: str, params: list):
            raise RuntimeError("rpc down")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc_down)
        assert await monitor_env._verify_release_outcome("0x" + "a1" * 32) == "unknown"


class TestReleaseGasPolicy:
    """ETH-14: _release_gas_limit — estimate x margin, floor, cap, fail closed.

    Post-Glamsterdam Sepolia a plain transfer to a fresh address estimates
    at ~207,391 (EIP-8037 state-gas) — a static 100k limit is a guaranteed
    out-of-gas revert. The release path must always estimate (or take the
    documented override) and refuse anything unverifiable.
    """

    def _estimator(self, monitor_env, monkeypatch, estimate_hex: str = "0x32a1f"):
        calls = []

        async def _rpc(method: str, params: list):
            calls.append((method, params))
            if method == "eth_estimateGas":
                return estimate_hex
            raise AssertionError(f"unexpected eth_rpc call {method}")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "")
        return calls

    @pytest.mark.asyncio
    async def test_estimate_times_margin(self, monitor_env, monkeypatch):
        """207,391 x 1.25 = 259,238.75 -> ceil 259,239."""
        calls = self._estimator(monitor_env, monkeypatch, "0x32a1f")
        limit = await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))
        assert limit == 259_239
        # The estimate call carries the exact (from, to, value) tuple.
        assert calls[0][0] == "eth_estimateGas"
        call = calls[0][1][0]
        assert call["to"] == "0x2222222222222222222222222222222222222222"
        assert call["value"] == hex(int(Decimal("0.001") * 10**18))
        assert call["from"].lower() == TEST_ETH_ADDRESS.lower()

    @pytest.mark.asyncio
    async def test_floor_applies_below_21000(self, monitor_env, monkeypatch):
        """A 15,000 estimate x 1.25 = 18,750 -> floored to 21,000."""
        self._estimator(monitor_env, monkeypatch, hex(15_000))
        limit = await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))
        assert limit == 21_000

    @pytest.mark.asyncio
    async def test_estimate_over_cap_fails_closed(self, monitor_env, monkeypatch):
        """500k x 1.25 exceeds the 300k cap -> raise before any signing."""
        self._estimator(monitor_env, monkeypatch, hex(500_000))
        with pytest.raises(RuntimeError, match="ETH_WITHDRAW_GAS_MAX"):
            await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))

    @pytest.mark.asyncio
    async def test_estimate_rpc_error_fails_closed(self, monitor_env, monkeypatch):
        async def _rpc_down(method: str, params: list):
            raise RuntimeError("rpc down")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc_down)
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "")
        with pytest.raises(RuntimeError):
            await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))

    @pytest.mark.asyncio
    async def test_estimate_failure_never_broadcasts(self, monitor_env, seed_withdrawal, monkeypatch):
        """An estimation error raises before intent persist or broadcast —
        _resolve_release_failure then proves 'not_sent' (no hash, no nonce)
        and refunds."""
        sent: list[str] = []

        async def _broadcast(raw: str) -> str:
            sent.append(raw)
            return "0x" + "ab" * 32

        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "")

        async def _coro(value):
            return value

        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))

        async def _rpc(method: str, params: list):
            if method == "eth_estimateGas":
                raise RuntimeError("estimation failed")
            return None  # outcome verification: nothing on chain

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        with pytest.raises(RuntimeError, match="estimation failed"):
            await monitor_env._release_eth_for_withdrawal(
                "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
            )
        assert sent == []
        # No intent was persisted — the row cannot look sent.
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "pending"
        assert record["eth_tx_hash"] is None
        assert record["release_nonce"] is None
        await monitor_env._resolve_release_failure(
            seed_withdrawal, "0x1111111111111111111111111111111111111111", Decimal("10"), RuntimeError("x")
        )
        # #5109: in flight, not refunded — the seal earns the status
        assert get_withdrawal_by_ait_tx_hash(seed_withdrawal)["status"] != "refunded"
        assert len(refunded) == 1

    @pytest.mark.asyncio
    async def test_explicit_override_skips_estimate(self, monitor_env, monkeypatch):
        """ETH_WITHDRAW_GAS=250000 override is honoured without any RPC."""

        async def _rpc(method: str, params: list):
            raise AssertionError("estimate must not be called under the override")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "250000")
        limit = await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))
        assert limit == 250_000

    @pytest.mark.asyncio
    async def test_override_over_cap_fails(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "400000")
        with pytest.raises(RuntimeError, match="outside"):
            await monitor_env._release_gas_limit("0x2222222222222222222222222222222222222222", Decimal("0.001"))

    @pytest.mark.asyncio
    async def test_release_uses_estimated_gas_in_signed_tx(self, monitor_env, seed_withdrawal, monkeypatch):
        """End-to-end: with the override cleared the signed tx carries the
        margined estimate, not a static limit."""

        async def _coro(value):
            return value

        monkeypatch.setattr(monitor_env, "_eth_balance", lambda a: asyncio.ensure_future(_coro(Decimal("0.1"))))
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))
        monkeypatch.setattr(monitor_env, "_eth_nonce", lambda a: asyncio.ensure_future(_coro(7)))
        monkeypatch.setattr(monitor_env, "ETH_WITHDRAW_GAS", "")

        async def _rpc(method: str, params: list):
            if method == "eth_estimateGas":
                return "0x32a1f"  # 207,391 — the post-Glamsterdam fresh-account cost
            raise AssertionError(f"unexpected {method}")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        sent = []

        async def _broadcast(raw: str) -> str:
            sent.append(raw)
            return "0x" + "ab" * 32

        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)
        await monitor_env._release_eth_for_withdrawal(
            "w1", seed_withdrawal, "0x2222222222222222222222222222222222222222", Decimal("0.001")
        )
        assert len(sent) == 1
        # Legacy typed-0 tx: rlp fields [nonce, gasPrice, gas, to, value, data, v, r, s]
        import rlp

        decoded = rlp.decode(bytes.fromhex(sent[0][2:]))
        gas_field = int.from_bytes(decoded[2], "big")
        assert gas_field == 259_239


class TestRetryResumeStatuses:
    """ETH-14: operator retry statuses — releasing_retry parks on proven
    failure instead of auto-refunding; needs_review_release is terminal
    for the machine (operator-only)."""

    @pytest.mark.asyncio
    async def test_releasing_retry_reverted_parks_no_refund(self, monitor_env, monkeypatch):
        """A retry whose receipt proves reverted parks at
        needs_review_release — the refund decision stays with the operator."""
        _seed_releasing("0x" + "b1" * 32, nonce=8, status="releasing_retry")
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x0", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
                "eth_getTransactionCount": "0x9",
            },
        )
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        result = await monitor_env._resume_unfinished_releases()
        assert result["parked"] == 1
        assert result["failed"] == 0
        assert refunded == []
        record = get_withdrawal_by_ait_tx_hash("0x" + "b1" * 32)
        assert record["status"] == "needs_review_release"
        assert record["refund_tx_hash"] is None

    @pytest.mark.asyncio
    async def test_releasing_retry_sent_completes(self, monitor_env, monkeypatch):
        """A retry verified sent completes the row the same as any release."""
        _seed_releasing("0x" + "b2" * 32, nonce=8, status="releasing_retry")
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
            },
        )
        result = await monitor_env._resume_unfinished_releases()
        assert result["completed"] == 1
        assert get_withdrawal_by_ait_tx_hash("0x" + "b2" * 32)["status"] == "completed"

    @pytest.mark.asyncio
    async def test_needs_review_release_not_resumed(self, monitor_env, monkeypatch):
        """Parked retry rows are not machine-resumable — only an operator
        action (release-retry or mark-review) may move them."""
        _seed_releasing("0x" + "b3" * 32, nonce=8, status="needs_review_release")
        result = await monitor_env._resume_unfinished_releases()
        assert result == {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}
        assert get_withdrawal_by_ait_tx_hash("0x" + "b3" * 32)["status"] == "needs_review_release"


class TestAbsenceGrace:
    """ETH-14b: a lagging / load-balanced RPC can report a just-broadcast
    release as absent (no tx, no receipt, nonce not pending). Treating
    that view as 'not_sent' refunds a send that may still seal — a double
    pay. Inside ETH_RELEASE_ABSENCE_GRACE_SECONDS an absence-only result
    is 'unknown'; a reverted receipt stays 'not_sent' at any age."""

    _ABSENT_RPC = {
        "eth_getTransactionByHash": None,
        "eth_getTransactionReceipt": None,
        "eth_getTransactionCount": "0x7",  # recorded nonce 7 — not consumed, not pending
    }

    @pytest.mark.asyncio
    async def test_young_absent_release_reports_unknown_no_refund(self, monitor_env, monkeypatch):
        ait = "0x" + "e1" * 32
        _seed_releasing(ait)
        _patch_rpc(monitor_env, monkeypatch, dict(self._ABSENT_RPC))

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["still_open"] == 1
        assert result["failed"] == 0
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_old_absent_release_needs_second_endpoint_to_refund(self, monitor_env, monkeypatch):
        """#3333: past the grace window a single endpoint's absence is NOT
        'not_sent' — the signed blob stays valid at a still-free nonce and
        a copy in another txpool could seal on top of the refund. Without
        ETH_VERIFY_RPC_URL agreement the row stays open, never refunded."""
        ait = "0x" + "e2" * 32
        _seed_releasing(ait)
        _backdate_release(ait, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_rpc(monitor_env, monkeypatch, dict(self._ABSENT_RPC))
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "")

        refunded = []

        async def _refund(recipient, amount):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["still_open"] == 1
        assert result["failed"] == 0
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_old_absent_release_refunds_when_second_endpoint_confirms(self, monitor_env, monkeypatch):
        """#3333: both endpoints agreeing the release is absent earns
        'not_sent' — the refund runs exactly as before."""
        ait = "0x" + "e6" * 32
        _seed_releasing(ait)
        _backdate_release(ait, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_rpc(monitor_env, monkeypatch, dict(self._ABSENT_RPC))
        _patch_absence_confirmed(monitor_env, monkeypatch)

        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["failed"] == 1
        assert len(refunded) == 1
        # #5109: in flight, not refunded — the seal earns the status
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] != "refunded"

    @pytest.mark.asyncio
    async def test_young_reverted_receipt_still_not_sent(self, monitor_env, monkeypatch):
        """A status-0 receipt is unambiguous — proven failure at any age,
        no grace delay before the refund."""
        ait = "0x" + "e3" * 32
        _seed_releasing(ait)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x0", "blockNumber": "0x64"},
                "eth_blockNumber": "0x67",
                "eth_getTransactionCount": "0x8",
            },
        )
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["failed"] == 1
        assert len(refunded) == 1
        # #5109: in flight, not refunded — the seal earns the status
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] != "refunded"

    @pytest.mark.asyncio
    async def test_young_absent_retry_stays_open_not_parked(self, monitor_env, monkeypatch):
        """releasing_retry takes the same grace: absent while young is
        'unknown' — it must NOT park at needs_review_release (that state
        means *proven* failure, not 'cannot see the tx yet')."""
        ait = "0x" + "e4" * 32
        _seed_releasing(ait, nonce=8, status="releasing_retry")
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x8",
            },
        )
        result = await monitor_env._resume_unfinished_releases()
        assert result["still_open"] == 1
        assert result["parked"] == 0
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing_retry"

    @pytest.mark.asyncio
    async def test_old_absent_retry_parks(self, monitor_env, monkeypatch):
        """Past the grace window the same absence is 'not_sent' — a retry
        parks for the operator, still never auto-refunded."""
        ait = "0x" + "e5" * 32
        _seed_releasing(ait, nonce=8, status="releasing_retry")
        _backdate_release(ait, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_absence_confirmed(monitor_env, monkeypatch)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x8",
            },
        )
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)

        result = await monitor_env._resume_unfinished_releases()
        assert result["parked"] == 1
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "needs_review_release"


class TestGraceLogLevel:
    """ETH-15: an in-grace absence is routine propagation lag — logged at
    INFO, never ERROR. 'unknown' for any other reason (or past the grace
    window) stays ERROR, since it means genuinely unverifiable."""

    _ABSENT_RPC = {
        "eth_getTransactionByHash": None,
        "eth_getTransactionReceipt": None,
        "eth_getTransactionCount": "0x7",  # recorded nonce 7 — free, not pending
    }

    def _monitor_records(self, caplog):
        return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "wallet_app.bridge.bridge_withdraw_monitor"]

    @pytest.mark.asyncio
    async def test_in_grace_absence_logs_info_not_error(self, monitor_env, monkeypatch, caplog):
        ait = "0x" + "f1" * 32
        _seed_releasing(ait)
        _patch_rpc(monitor_env, monkeypatch, dict(self._ABSENT_RPC))

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        msgs = self._monitor_records(caplog)
        assert any(lvl == logging.INFO and "absence grace" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_non_absence_unknown_still_errors(self, monitor_env, monkeypatch, caplog):
        """Nonce consumed without a qualifying receipt is 'unknown' for a
        real reason — ERROR even on a young row."""
        ait = "0x" + "f2" * 32
        _seed_releasing(ait, nonce=7)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": None,
                "eth_getTransactionCount": "0x9",  # nonce 7 spent, hash unseen
            },
        )

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        msgs = self._monitor_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m for lvl, m in msgs)
        assert not any(lvl == logging.INFO and "absence grace" in m for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_unknown_after_grace_still_errors(self, monitor_env, monkeypatch, caplog):
        """A tx seen by the node but unmined stays 'unknown' past grace —
        ERROR, not the routine in-grace INFO."""
        ait = "0x" + "f3" * 32
        _seed_releasing(ait)
        _backdate_release(ait, monitor_env.ETH_RELEASE_ABSENCE_GRACE_SECONDS + 60)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": {"hash": "0x" + "ab" * 32},
                "eth_getTransactionReceipt": None,
            },
        )

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        msgs = self._monitor_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_young_unmined_tx_logs_info(self, monitor_env, monkeypatch, caplog):
        """ETH-18 (the ETH-16 case): the broadcast tx is visible but not yet
        mined — a routine delay, logged below ERROR with the reason and age."""
        ait = "0x" + "f4" * 32
        _seed_releasing(ait)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": {"hash": "0x" + "ab" * 32},
                "eth_getTransactionReceipt": None,
            },
        )

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"
        msgs = self._monitor_records(caplog)
        assert any(lvl == logging.INFO and "reason=chain_view" in m and "age=" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_young_shallow_receipt_logs_info(self, monitor_env, monkeypatch, caplog):
        """ETH-18: a mined-but-shallow receipt (below ETH_RELEASE_CONFIRMATIONS)
        is the same routine delay — INFO, never the 'needs review' ERROR."""
        ait = "0x" + "f5" * 32
        _seed_releasing(ait)
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": {"hash": "0x" + "ab" * 32},
                "eth_getTransactionReceipt": {"status": "0x1", "blockNumber": "0x1f4"},
                "eth_blockNumber": "0x1f4",  # depth 1 < ETH_RELEASE_CONFIRMATIONS=3
            },
        )

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"
        msgs = self._monitor_records(caplog)
        assert any(lvl == logging.INFO and "reason=chain_view" in m and "age=" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_young_nonce_pending_logs_info(self, monitor_env, monkeypatch, caplog):
        """ETH-18: tx hash invisible but the recorded nonce sits in the
        pending pool — routine propagation lag, below ERROR."""
        ait = "0x" + "f6" * 32
        _seed_releasing(ait, nonce=7)

        async def _fake_rpc(method: str, params: list):
            if method == "eth_getTransactionCount":
                return "0x8" if params[1] == "pending" else "0x7"
            return None

        monkeypatch.setattr(monitor_env, "_eth_rpc", _fake_rpc)

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"
        msgs = self._monitor_records(caplog)
        assert any(lvl == logging.INFO and "reason=nonce_pending" in m and "age=" in m for lvl, m in msgs)
        assert not any(lvl >= logging.ERROR for lvl, m in msgs)

    @pytest.mark.asyncio
    async def test_verify_error_logs_error(self, monitor_env, monkeypatch, caplog):
        """An RPC failure is never routine — verify_error keeps ERROR even
        on a just-broadcast row, and the reason is named in the line."""
        ait = "0x" + "f7" * 32
        _seed_releasing(ait)

        async def _failing_rpc(method: str, params: list):
            raise RuntimeError("RPC unreachable")

        monkeypatch.setattr(monitor_env, "_eth_rpc", _failing_rpc)

        with caplog.at_level(logging.INFO, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            result = await monitor_env._resume_unfinished_releases()

        assert result["still_open"] == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"
        msgs = self._monitor_records(caplog)
        assert any(lvl >= logging.ERROR and "unverifiable" in m and "reason=verify_error" in m for lvl, m in msgs)


class TestWithdrawSealDepth:
    """F3: a BRIDGE_WITHDRAW is released only once it is buried by
    BRIDGE_WITHDRAW_SEAL_DEPTH — tip-block and orphaned withdraws never pay."""

    def _wire_poll(self, monitor_env, monkeypatch, head=100):
        """Enable the poll path with stubbed chain/RPC boundaries."""
        monkeypatch.setattr(monitor_env, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(monitor_env, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(monitor_env, "WITHDRAW_SEAL_DEPTH", 3)

        async def _resume():
            return {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}

        async def _head():
            return head

        monkeypatch.setattr(monitor_env, "_resume_unfinished_releases", _resume)
        monkeypatch.setattr(monitor_env, "_fetch_chain_head_height", _head)

        async def _price(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)
        released = []

        async def _release(wid, h, addr, amt, **kw):
            from wallet_app.bridge.bridge_db import update_withdrawal_status

            released.append((wid, h, addr, amt))
            # Mirror the real path: the release persists intent before broadcast.
            update_withdrawal_status(h, "releasing", eth_tx_hash="0x" + "cc" * 32, release_nonce=7)
            return "0x" + "cc" * 32

        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release)
        return released

    def _tx(self, tx_id: int, height: int, eth_address: str | None = "0x" + "22" * 20, value: int = 10**18):
        return {
            "transaction_id": tx_id,
            "tx_hash": f"0x{tx_id:064x}",
            "hash": f"0x{tx_id:064x}",
            "block_height": height,
            "block_hash": f"0x{'ab' * 32}",
            "status": "confirmed",
            "sender": "0x" + "11" * 20,
            "from": "0x" + "11" * 20,
            "payload": {"eth_address": eth_address} if eth_address else {},
            "value": value,
            "type": "BRIDGE_WITHDRAW",
        }

    @pytest.mark.asyncio
    async def test_tip_withdrawal_not_released(self, monitor_env, monkeypatch):
        """A withdraw sealed in the head block itself waits for depth."""
        released = self._wire_poll(monitor_env, monkeypatch, head=100)

        async def _fetch(before_id=None):
            return [self._tx(1, 100)] if before_id is None else []

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["awaiting_depth"] == 1
        assert released == []
        row = get_withdrawal_by_ait_tx_hash(f"0x{1:064x}")
        assert row["status"] == "awaiting_depth"
        assert row["ait_block_height"] == 100

    @pytest.mark.asyncio
    async def test_deep_withdrawal_released(self, monitor_env, monkeypatch):
        """head(100) - height(50) = 50 >= depth(3) — canonical recheck passes."""
        released = self._wire_poll(monitor_env, monkeypatch, head=100)
        tx = self._tx(1, 50)

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        async def _canonical(h):
            return {"block_height": 50, "block_hash": tx["block_hash"], "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["released"] == 1
        assert len(released) == 1
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"])["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_orphaned_withdrawal_never_released(self, monitor_env, monkeypatch):
        """A deep withdraw that vanished from the canonical chain pays nothing."""
        released = self._wire_poll(monitor_env, monkeypatch, head=100)

        async def _fetch(before_id=None):
            return [self._tx(1, 50)] if before_id is None else []

        async def _gone(h):
            return None

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _gone)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["orphaned"] == 1
        assert released == []
        assert get_withdrawal_by_ait_tx_hash(f"0x{1:064x}")["status"] == "orphaned"

    @pytest.mark.asyncio
    async def test_awaiting_depth_row_releases_when_buried(self, monitor_env, monkeypatch):
        """A row parked shallow is promoted and released once depth clears."""
        released = self._wire_poll(monitor_env, monkeypatch, head=200)
        ait = f"0x{7:064x}"
        insert_withdrawal(
            ait_tx_hash=ait,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            ait_block_height=190,
            ait_block_hash="0x" + "ab" * 32,
        )

        async def _canonical(h):
            return {"block_height": 190, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        async def _fetch(before_id=None):
            return []

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)
        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        await monitor_env.poll_withdrawals_once()
        assert len(released) == 1
        row = get_withdrawal_by_ait_tx_hash(ait)
        assert row["status"] == "releasing"
        assert row["amount_eth"] == Decimal("0.001")

    @pytest.mark.asyncio
    async def test_resealed_withdrawal_restarts_depth_wait(self, monitor_env, monkeypatch):
        """A withdraw that re-sealed at a new height waits on the new height."""
        released = self._wire_poll(monitor_env, monkeypatch, head=100)
        tx = self._tx(1, 50)

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        async def _moved(h):
            return {"block_height": 99, "block_hash": "0x" + "cd" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _moved)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["awaiting_depth"] == 1
        assert released == []
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["ait_block_height"] == 99


class TestWithdrawPaginationAndRejects:
    """F3: page past the first 50 rows; every fetched row lands in the ledger."""

    def _wire_poll(self, monitor_env, monkeypatch, head=1000):
        from apps.wallet.tests.test_bridge_withdraw_monitor import TestWithdrawSealDepth as _T

        return _T()._wire_poll(monitor_env, monkeypatch, head=head)

    @pytest.mark.asyncio
    async def test_burst_of_120_all_ledgered(self, monitor_env, monkeypatch):
        """120 pending withdraws across 3 pages all get rows in one poll."""
        released = self._wire_poll(monitor_env, monkeypatch, head=1000)
        pages: dict[int | None, list[dict]] = {}
        all_tx = [
            TestWithdrawSealDepth()._tx(i, 500, eth_address=f"0x{i:040x}")
            for i in range(130, 9, -1)  # newest-first ids 130..10
        ]
        # Page 1: newest 50 (ids 130..81 → before_id=81), page 2: 80..31,
        # page 3: 30..10 — the cursor is the lowest id of the previous page.
        pages[None] = all_tx[:50]
        pages[81] = all_tx[50:100]
        pages[31] = all_tx[100:]

        async def _fetch(before_id=None):
            return pages.get(before_id, [])

        async def _canonical(h):
            return {"block_height": 500, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["scanned"] == 121
        assert summary["released"] == 121
        assert len(released) == 121

    @pytest.mark.asyncio
    async def test_mid_scan_rpc_failure_resumes_tail_next_poll(self, monitor_env, monkeypatch):
        """#2918: an RPC failure mid-scan must not strand the unscanned tail —
        the persisted cursor lets the next poll jump past the known head
        instead of breaking on an all-duplicate first page."""
        from wallet_app.bridge.bridge_db import get_withdraw_scan_cursor

        self._wire_poll(monitor_env, monkeypatch, head=1000)
        monkeypatch.setattr(monitor_env, "_WITHDRAW_PAGE_SIZE", 3)
        monkeypatch.setattr(monitor_env, "_MAX_PAGES_PER_POLL", 5)
        t = TestWithdrawSealDepth()
        pages = {
            None: [t._tx(i, 500) for i in (10, 9, 8)],
            8: [t._tx(i, 500) for i in (7, 6, 5)],
            5: [t._tx(i, 500) for i in (4,)],
        }
        fail = {"armed": True}

        async def _flaky(before_id=None):
            if before_id == 8 and fail["armed"]:
                fail["armed"] = False
                raise RuntimeError("rpc down mid-scan")
            return pages.get(before_id, [])

        async def _canonical(h):
            return {"block_height": 500, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _flaky)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        with pytest.raises(RuntimeError, match="rpc down mid-scan"):
            await monitor_env.poll_withdrawals_once()

        # Page 1 ledgered; the cursor sits at its bottom so the next poll
        # jumps straight to the owed tail.
        assert get_withdraw_scan_cursor() == 8

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["released"] == 4
        assert get_withdraw_scan_cursor() is None
        for i in range(4, 11):
            assert get_withdrawal_by_ait_tx_hash(f"0x{i:064x}") is not None

    @pytest.mark.asyncio
    async def test_page_cap_backlog_drains_over_polls(self, monitor_env, monkeypatch):
        """#2918: a backlog deeper than one poll's page budget must not strand —
        each poll resumes at the persisted cursor and drains the next slice."""
        from wallet_app.bridge.bridge_db import get_withdraw_scan_cursor

        released = self._wire_poll(monitor_env, monkeypatch, head=1000)
        monkeypatch.setattr(monitor_env, "_WITHDRAW_PAGE_SIZE", 3)
        monkeypatch.setattr(monitor_env, "_MAX_PAGES_PER_POLL", 2)
        t = TestWithdrawSealDepth()
        pages = {
            None: [t._tx(i, 500) for i in (7, 6, 5)],
            5: [t._tx(i, 500) for i in (4, 3, 2)],
            2: [t._tx(i, 500) for i in (1,)],
        }

        async def _fetch(before_id=None):
            return pages.get(before_id, [])

        async def _canonical(h):
            return {"block_height": 500, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        s1 = await monitor_env.poll_withdrawals_once()
        assert s1["released"] == 6
        assert get_withdraw_scan_cursor() == 2

        s2 = await monitor_env.poll_withdrawals_once()
        # First page is now all duplicates -> jump to the owed cursor -> the
        # remaining tail row is ledgered and the cursor clears.
        assert s2["released"] == 1
        assert s2["scanned"] == 4
        assert get_withdraw_scan_cursor() is None
        assert len(released) == 7

    @pytest.mark.asyncio
    async def test_bad_address_produces_rejected_row_and_refund(self, monitor_env, monkeypatch):
        """An invalid eth_address is ledgered 'rejected' and the AIT refunded —
        #5027: through the proof-gated pass once the burn is deep+canonical,
        never inline inside the scan that first sees it."""
        self._wire_poll(monitor_env, monkeypatch, head=1000)
        tx = TestWithdrawSealDepth()._tx(1, 500, eth_address="not-an-address")

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        refunded = []

        async def _refund(h, user, gross, reason, **_kw):
            refunded.append((h, user, gross, reason))
            from wallet_app.bridge.bridge_db import update_withdrawal_status

            update_withdrawal_status(h, "refunded", refund_tx_hash="0x" + "dd" * 32, error=reason)

        async def _canonical(h):
            return {"block_height": 500, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_refund_withdrawal", _refund)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["rejected"] == 1
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "rejected"
        assert "invalid eth_address" in row["error"]
        assert refunded == [], "the scan itself never refunds — the pass owns it"

        # The next poll's pass proves the deep canonical burn and refunds once.
        ledgered = row["amount_ait"]
        await monitor_env.poll_withdrawals_once()
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "refunded"
        from decimal import Decimal

        # The pass refunds exactly the ledgered amount — the row is the
        # decision record; amount_ait round-trips the REAL column the same
        # way every other lane's pricing does (#5011 accepted the same
        # posture for the refund finish path).
        assert len(refunded) == 1 and refunded[0][2] == Decimal(str(ledgered))

    @pytest.mark.asyncio
    async def test_below_minimum_rejected_no_silent_drop(self, monitor_env, monkeypatch):
        """A dust withdraw gets a rejected row — never silently skipped."""
        self._wire_poll(monitor_env, monkeypatch, head=1000)
        tx = TestWithdrawSealDepth()._tx(1, 500, value=1)  # 1 unit << MIN_AIT_WITHDRAW

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["rejected"] == 1
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "rejected"
        assert "below MIN_AIT_WITHDRAW" in row["error"]

    @pytest.mark.asyncio
    async def test_missing_head_skips_scan(self, monitor_env, monkeypatch):
        """An unreadable chain head fails closed — nothing is processed."""
        monkeypatch.setattr(monitor_env, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(monitor_env, "WITHDRAW_ENABLED", True)

        async def _resume():
            return {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}

        async def _no_head():
            raise RuntimeError("rpc down")

        monkeypatch.setattr(monitor_env, "_resume_unfinished_releases", _resume)
        monkeypatch.setattr(monitor_env, "_fetch_chain_head_height", _no_head)

        called = []

        async def _fetch(before_id=None):
            called.append(before_id)
            return []

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["skipped"] is True
        assert called == []


class TestFailedSealedLeg:
    """#1916: sync_block_import stores apply-failed txs status='failed' WITH a
    block_height. Height alone is not proof the AIT leg applied — a
    failed-sealed BRIDGE_WITHDRAW must never release ETH, and must never
    trigger the AIT refund path (nothing was burned to refund)."""

    @pytest.mark.parametrize("bad_status", ["failed", "rejected", None])
    @pytest.mark.asyncio
    async def test_non_confirmed_sealed_tx_is_orphaned_without_refund(self, monitor_env, monkeypatch, bad_status):
        from unittest.mock import AsyncMock

        refund = AsyncMock()
        release = AsyncMock()
        monkeypatch.setattr(monitor_env, "_refund_withdrawal", refund)
        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", release)

        tx = {
            "tx_hash": "0x" + "f" * 64,
            "sender": "0x" + "11" * 20,
            "payload": {"eth_address": "0x" + "22" * 20},
            "value": 10**18,
            "block_height": 100,
            "block_hash": "0x" + "ab" * 32,
            "status": bad_status,
        }
        outcome = await monitor_env._process_withdrawal(tx, head_height=200)
        assert outcome == "orphaned"
        record = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert record is not None
        assert record["status"] == "orphaned"
        assert "no value moved" in record["error"]
        refund.assert_not_called()
        release.assert_not_called()

    @pytest.mark.asyncio
    async def test_canonical_failed_status_orphans_awaiting_depth(self, monitor_env, monkeypatch):
        """A row already awaiting depth whose canonical tx reads 'failed'
        must orphan on the drain pass — never release."""
        from unittest.mock import AsyncMock

        tx_hash = "0x" + "e" * 64
        insert_withdrawal(
            ait_tx_hash=tx_hash,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("10"),
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            ait_block_height=100,
            ait_block_hash="0x" + "ab" * 32,
        )

        async def _canonical(h):
            return {"block_height": 100, "block_hash": "0x" + "ab" * 32, "status": "failed"}

        release = AsyncMock()
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)
        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", release)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["orphaned"] == 1
        record = get_withdrawal_by_ait_tx_hash(tx_hash)
        assert record["status"] == "orphaned"
        release.assert_not_called()


class TestTxSealedConfirmed:
    """The shared predicate every AIT-side consumer now gates on (#1916)."""

    @pytest.mark.parametrize(
        "tx,expected",
        [
            ({"block_height": 5, "status": "confirmed"}, True),
            ({"block_height": 5, "status": "failed"}, False),
            ({"block_height": 5, "status": "rejected"}, False),
            ({"block_height": 5}, False),  # missing status -> not sealed
            ({"block_height": 5, "status": "pending"}, False),
            ({"status": "confirmed"}, False),  # no height -> not sealed
            ({}, False),
        ],
    )
    def test_predicate(self, monitor_env, tx, expected):
        assert monitor_env.tx_sealed_confirmed(tx) is expected


class TestEthReleaseFileLock:
    """#1921 (WITHDRAW-RETRY-LOCK-1): the release lanes' nonce→sign→record→
    broadcast section is serialized across processes by the
    ``<db>.eth_release.lock`` flock — the withdraw_admin CLI is a separate
    process signing from the same ETH_WALLET_ADDRESS nonce space."""

    @pytest.mark.asyncio
    async def test_release_waits_for_foreign_flock(self, monitor_env, seed_withdrawal, monkeypatch):
        import fcntl
        import os

        from wallet_app.bridge import bridge_db

        async def _coro(value):
            return value

        monkeypatch.setattr(monitor_env, "_eth_balance", lambda a: asyncio.ensure_future(_coro(Decimal("0.1"))))
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))

        async def _nonce(address):
            return 7

        sent = []

        async def _broadcast(raw: str) -> str:
            sent.append(raw)
            return "0x" + "00" * 32

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        # Another process (the withdraw_admin CLI) holds the flock.
        lock_path = f"{bridge_db.DB_PATH}.eth_release.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            task = asyncio.create_task(
                monitor_env._release_eth_for_withdrawal(
                    withdrawal_id="withdrawal_lock_test",
                    ait_tx_hash=seed_withdrawal,
                    eth_address="0x2222222222222222222222222222222222222222",
                    amount_eth=Decimal("0.001"),
                )
            )
            await asyncio.sleep(0.4)
            assert not task.done(), "release proceeded while the foreign flock was held"
            assert sent == []
            # Row must still be 'pending' — the intent write happens inside
            # the locked section, after the nonce is chosen.
            record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
            assert record["status"] == "pending"
        finally:
            os.close(fd)  # releases the flock — the lane proceeds

        eth_tx_hash = await task
        assert eth_tx_hash.startswith("0x")
        assert len(sent) == 1
        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "releasing"
        assert record["eth_tx_hash"] == eth_tx_hash

    @pytest.mark.asyncio
    async def test_lock_helpers_reentrant_in_process(self, monitor_env):
        """The admin CLI holds the flock around its whole command while
        _release_eth_for_withdrawal takes it again inside — the hold
        registry must make that re-entrant, never self-deadlocking."""
        import fcntl
        import os

        from wallet_app.bridge import bridge_db

        outer = bridge_db.try_eth_release_lock()
        assert outer is not None
        try:
            inner = bridge_db.try_eth_release_lock()
            assert inner == outer
            bridge_db.release_eth_release_lock(inner)
            # Still held — the outer hold keeps the file locked.
            probe = os.open(f"{bridge_db.DB_PATH}.eth_release.lock", os.O_RDWR)
            with pytest.raises(OSError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.close(probe)
        finally:
            bridge_db.release_eth_release_lock(outer)
        # Fully released — a fresh try succeeds again.
        fd = bridge_db.try_eth_release_lock()
        assert fd is not None
        bridge_db.release_eth_release_lock(fd)


class TestShallowRevertedReceipt:
    """#2919: a status-0 receipt below ETH_RELEASE_CONFIRMATIONS depth is
    NOT proof of 'not_sent' — the revert can still reorg out and re-seal
    as a success, which would pay the ETH while the row already refunded
    the AIT. Mirror withdraw_admin._release_verdict's depth gate."""

    @pytest.mark.asyncio
    async def test_shallow_revert_is_unknown_not_refunded(self, monitor_env, monkeypatch):
        _seed_releasing("0x" + "b7" * 32, nonce=7)
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        # Receipt reverted at 0x66, head 0x67 -> depth 2 < 3.
        _patch_rpc(
            monitor_env,
            monkeypatch,
            {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x0", "blockNumber": "0x66"},
                "eth_blockNumber": "0x67",
                "eth_getTransactionCount": "0x8",
            },
        )
        result = await monitor_env._resume_unfinished_releases()
        assert result["still_open"] == 1
        assert refunded == []
        assert get_withdrawal_by_ait_tx_hash("0x" + "b7" * 32)["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_buried_revert_still_refunds_once(self, monitor_env, monkeypatch):
        """Once the revert reaches confirmation depth the same receipt
        resolves 'not_sent' and refunds exactly once — the gate delays,
        never suppresses, a proven revert."""
        _seed_releasing("0x" + "b8" * 32, nonce=7)
        refunded = []

        async def _refund(recipient, amount, **kwargs):
            refunded.append((recipient, amount))
            return "0xait_refund"

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _refund)
        chain_head = {"block": "0x67"}  # receipt 0x66 -> depth 2 < 3

        async def _rpc(method: str, params: list):
            if method == "eth_blockNumber":
                return chain_head["block"]
            return {
                "eth_getTransactionByHash": None,
                "eth_getTransactionReceipt": {"status": "0x0", "blockNumber": "0x66"},
                "eth_getTransactionCount": "0x8",
            }.get(method)

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        first = await monitor_env._resume_unfinished_releases()
        assert first["still_open"] == 1
        assert refunded == []
        # Chain advances: depth becomes 3 -> the revert is proven.
        chain_head["block"] = "0x68"
        second = await monitor_env._resume_unfinished_releases()
        assert second["failed"] == 1
        assert len(refunded) == 1
        # #5109: in flight, not refunded — the seal earns the status
        assert get_withdrawal_by_ait_tx_hash("0x" + "b8" * 32)["status"] != "refunded"


class TestMempoolPendingCanonical:
    """#2920: the canonical re-check treated a mempool-pending view
    (``state: "pending"``, no sealed status) the same as a failed leg —
    terminal 'orphaned'. A reorged-out withdraw that later re-seals then
    loses its payout forever. Pending must keep the row rechecking."""

    @pytest.mark.asyncio
    async def test_pending_canonical_view_parks_awaiting_depth(self, monitor_env, monkeypatch):
        tx = TestWithdrawSealDepth()._tx(1, 50)

        async def _pending(h):
            # The #2457 pending view: pooled envelope, no sealed fields.
            return {"tx_hash": tx["tx_hash"], "state": "pending"}

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _pending)
        outcome = await monitor_env._process_withdrawal(tx, head_height=100)

        assert outcome == "awaiting_depth"
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "awaiting_depth"
        assert "mempool-pending" in (row["error"] or "")

    @pytest.mark.asyncio
    async def test_drain_keeps_pending_row_waiting_then_releases(self, monitor_env, monkeypatch):
        """An awaiting_depth row whose canonical view is mempool-pending
        stays put; once the tx re-seals deep enough it releases."""
        released = TestWithdrawSealDepth()._wire_poll(monitor_env, monkeypatch, head=200)
        ait = f"0x{9:064x}"
        insert_withdrawal(
            ait_tx_hash=ait,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            ait_block_height=190,
            ait_block_hash="0x" + "ab" * 32,
        )
        view = {"mode": "pending"}

        async def _canonical(h):
            if view["mode"] == "pending":
                return {"tx_hash": ait, "state": "pending"}
            return {"block_height": 190, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        async def _fetch(before_id=None):
            return []

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)
        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        assert drained["orphaned"] == 0
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "awaiting_depth"
        assert released == []

        # The tx re-seals — the next drain promotes and releases it.
        view["mode"] = "sealed"
        await monitor_env._drain_awaiting_depth(200)
        assert len(released) == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"


class TestErrorRowLedger(TestWithdrawSealDepth):
    """#3335: an 'error' outcome must still leave a resumable ledger row —
    without one the scan cursor forgets the tx once newer withdrawals fill
    page 1, and the burned AIT has no row, no release and no refund."""

    @pytest.mark.asyncio
    async def test_pricing_error_ledgers_awaiting_depth_and_drain_heals(self, monitor_env, monkeypatch):
        released = self._wire_poll(monitor_env, monkeypatch, head=100)
        tx = self._tx(1, 50)

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        async def _canonical(h):
            return {"block_height": 50, "block_hash": tx["block_hash"], "status": "confirmed"}

        async def _price_fails(gross):
            raise RuntimeError("pricing rpc down")

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)
        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price_fails)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["error"] == 1
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row is not None
        assert row["status"] == "awaiting_depth"
        assert released == []

        # Next poll the row dedupes; the awaiting-depth drain owns the retry
        # and releases once pricing recovers.
        async def _price_ok(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price_ok)
        # The next poll's awaiting-depth drain (which runs before the scan)
        # owns the retry: re-price, CAS pending, release — while the scan
        # itself dedupes the row.
        summary2 = await monitor_env.poll_withdrawals_once()
        assert summary2["duplicate"] == 1
        assert len(released) == 1
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"])["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_processing_exception_ledgers_row(self, monitor_env, monkeypatch):
        self._wire_poll(monitor_env, monkeypatch, head=100)
        tx = self._tx(2, 50)

        async def _fetch(before_id=None):
            return [tx] if before_id is None else []

        async def _canonical_boom(h):
            raise RuntimeError("canonical rpc down")

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical_boom)

        summary = await monitor_env.poll_withdrawals_once()
        assert summary["error"] == 1
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row is not None
        assert row["status"] == "awaiting_depth"
        # #3338 composition: even scan-error rows carry the best-effort
        # reserve estimate when pricing itself is healthy.
        assert Decimal(str(row["amount_eth"])) == Decimal("0.001")

    @pytest.mark.asyncio
    async def test_existing_row_left_authoritative(self, monitor_env):
        """A row that already exists (e.g. a priced 'pending' row whose
        release raised mid-flight) is left untouched — the error-ledger
        must not downgrade it to awaiting_depth."""
        tx_hash = "0x" + "33" * 32
        insert_withdrawal(
            ait_tx_hash=tx_hash,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("10"),
            fee_ait=Decimal("0.05"),
            net_ait=Decimal("9.95"),
            amount_eth=Decimal("0.001"),
            status="pending",
        )
        await monitor_env._ledger_error_withdrawal(
            {
                "tx_hash": tx_hash,
                "sender": "0x" + "11" * 20,
                "payload": {"eth_address": "0x" + "22" * 20},
                "value": 10**18,
                "block_height": 50,
            }
        )
        row = get_withdrawal_by_ait_tx_hash(tx_hash)
        assert row["status"] == "pending"
        assert Decimal(str(row["amount_eth"])) == Decimal("0.001")


class TestRejectedThenSealed:
    """#3326/AUDIT-WALLET-WITHDRAW-REJECTED-THEN-SEALED-ORPHANED-1: an
    apply-rejected listing (status 'rejected', no block_height — documented
    non-terminal) was ledgered 'orphaned' for good; when the identical tx
    later sealed (#2745 flips the chain row to confirmed) the scan deduped
    it 'duplicate' — the burned AIT was never paid out or refunded."""

    def _unsealed_tx(self, tx_id: int, status: str) -> dict:
        return {
            "transaction_id": tx_id,
            "tx_hash": f"0x{tx_id:064x}",
            "hash": f"0x{tx_id:064x}",
            "block_height": None,
            "block_hash": None,
            "status": status,
            "sender": "0x" + "11" * 20,
            "from": "0x" + "11" * 20,
            "payload": {"eth_address": "0x" + "22" * 20},
            "value": 10**18,
            "type": "BRIDGE_WITHDRAW",
        }

    @pytest.mark.parametrize("bad_status", ["rejected", "pending", None])
    @pytest.mark.asyncio
    async def test_unsealed_nonconfirmed_listing_not_ledgered(self, monitor_env, bad_status):
        """An unsealed non-confirmed listing is skipped entirely — no
        ledger row, so the next scan re-evaluates it. 'rejected' is
        documented non-terminal; 'pending'/missing-status unsealed rows
        are the same class."""
        tx = self._unsealed_tx(1, bad_status)
        outcome = await monitor_env._process_withdrawal(tx, head_height=200)
        assert outcome == "awaiting_seal"
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"]) is None

    @pytest.mark.asyncio
    async def test_sealed_nonconfirmed_still_orphans(self, monitor_env):
        """The orphan rule narrows, it does not disappear: a SEALED
        non-confirmed row ('failed' carries a block_height — terminal)
        still ledgers 'orphaned' with no refund."""
        tx = self._unsealed_tx(2, "failed")
        tx["block_height"] = 100
        tx["block_hash"] = "0x" + "ab" * 32
        outcome = await monitor_env._process_withdrawal(tx, head_height=200)
        assert outcome == "orphaned"
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"])["status"] == "orphaned"

    @pytest.mark.asyncio
    async def test_rejected_canonical_view_parks_awaiting_depth(self, monitor_env, monkeypatch):
        """canonical_recheck_verdict treats 'rejected' like 'pending': the
        apply-rejected canonical view is unsealed, not a dead burn — the
        row waits for re-seal instead of orphaning."""
        monkeypatch.setattr(monitor_env, "WITHDRAW_SEAL_DEPTH", 3)
        tx = TestWithdrawSealDepth()._tx(3, 50)

        async def _rejected(h):
            return {"tx_hash": tx["tx_hash"], "status": "rejected"}

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _rejected)
        outcome = await monitor_env._process_withdrawal(tx, head_height=100)
        assert outcome == "awaiting_depth"
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "awaiting_depth"

    @pytest.mark.asyncio
    async def test_drain_keeps_rejected_canonical_row_waiting(self, monitor_env, monkeypatch):
        """An awaiting_depth row whose canonical view reads 'rejected'
        stays put — never orphaned while the tx may still seal."""
        released = TestWithdrawSealDepth()._wire_poll(monitor_env, monkeypatch, head=200)
        ait = f"0x{8:064x}"
        insert_withdrawal(
            ait_tx_hash=ait,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            ait_block_height=190,
            ait_block_hash="0x" + "ab" * 32,
        )

        async def _rejected(h):
            return {"tx_hash": ait, "status": "rejected"}

        async def _fetch(before_id=None):
            return []

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _rejected)
        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        assert drained["orphaned"] == 0
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "awaiting_depth"
        assert released == []

    @pytest.mark.asyncio
    async def test_confirmed_row_supersedes_orphaned(self, monitor_env, monkeypatch):
        """The audit's core: a row orphaned on the rejected listing is
        corrected in place when the identical tx seals confirmed — it
        re-enters awaiting_depth and releases through the normal path."""
        released = TestWithdrawSealDepth()._wire_poll(monitor_env, monkeypatch, head=100)
        tx = TestWithdrawSealDepth()._tx(4, 50)
        # The stale row the old code left behind.
        insert_withdrawal(
            ait_tx_hash=tx["tx_hash"],
            from_address=tx["sender"],
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="orphaned",
            error="AIT leg sealed with status 'rejected' — no value moved, nothing owed",
            ait_block_height=None,
            ait_block_hash=None,
        )

        async def _canonical(h):
            return {"block_height": 50, "block_hash": tx["block_hash"], "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)
        outcome = await monitor_env._process_withdrawal(tx, head_height=100)
        assert outcome == "awaiting_depth"
        row = get_withdrawal_by_ait_tx_hash(tx["tx_hash"])
        assert row["status"] == "awaiting_depth"
        assert row["ait_block_height"] == 50
        assert "superseded" in (row["error"] or "")

        # The drain promotes and releases it — the payout is no longer lost.
        async def _fetch(before_id=None):
            return []

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)
        await monitor_env.poll_withdrawals_once()
        assert len(released) == 1
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"])["status"] == "releasing"

    @pytest.mark.asyncio
    async def test_orphaned_row_not_superseded_by_unconfirmed_tx(self, monitor_env):
        """Supersede is confirmed-only: an orphaned row meeting a still-
        unconfirmed listing stays 'duplicate' — terminal stays terminal
        until the chain proves the burn."""
        tx = self._unsealed_tx(5, "rejected")
        insert_withdrawal(
            ait_tx_hash=tx["tx_hash"],
            from_address=tx["sender"],
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="orphaned",
        )
        outcome = await monitor_env._process_withdrawal(tx, head_height=200)
        assert outcome == "duplicate"
        assert get_withdrawal_by_ait_tx_hash(tx["tx_hash"])["status"] == "orphaned"


class TestAwaitingDepthPreIntentFailures:
    """#3327: a transient failure BEFORE any release intent persists must
    leave the row for the next poll — never reach _resolve_release_failure,
    which reads 'no intent recorded' as proven not_sent and refunds a burn
    that may still be shallow or reorgable (the double credit)."""

    @staticmethod
    def _awaiting_row(ait: str) -> None:
        insert_withdrawal(
            ait_tx_hash=ait,
            from_address="0x" + "11" * 20,
            eth_address="0x" + "22" * 20,
            amount_ait=Decimal("1"),
            fee_ait=Decimal("0"),
            net_ait=Decimal("1"),
            amount_eth=Decimal("0"),
            status="awaiting_depth",
            ait_block_height=100,
            ait_block_hash="0x" + "ab" * 32,
        )

    @staticmethod
    def _confirmed(h):
        async def _c(h_):
            return {"block_height": 100, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        return _c

    @pytest.mark.asyncio
    async def test_connect_error_leaves_row_and_never_resolves(self, monitor_env, monkeypatch):
        """The audit pin: ConnectError inside _fetch_withdraw_tx — the row
        stays awaiting_depth, the resolver is never invoked, and the next
        healthy poll releases normally."""
        import httpx
        from unittest.mock import AsyncMock

        from wallet_app.bridge.bridge_db import update_withdrawal_status

        ait = "0x" + "f" * 64
        self._awaiting_row(ait)
        resolve = AsyncMock()
        monkeypatch.setattr(monitor_env, "_resolve_release_failure", resolve)

        async def _down(h):
            raise httpx.ConnectError("rpc down", request=httpx.Request("GET", "http://localhost:0/rpc"))

        released = []

        async def _release(wid, h, addr, amt, **kw):
            released.append(h)
            update_withdrawal_status(h, "releasing", eth_tx_hash="0x" + "cc" * 32, release_nonce=7)
            return "0x" + "cc" * 32

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _down)
        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release)

        async def _price(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        assert drained["orphaned"] == 0
        row = get_withdrawal_by_ait_tx_hash(ait)
        assert row["status"] == "awaiting_depth"
        resolve.assert_not_awaited()
        assert released == []

        # RPC recovers — the next drain promotes and releases the same row.
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", self._confirmed(200))
        await monitor_env._drain_awaiting_depth(200)
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "releasing"
        assert released == [ait]

    @pytest.mark.asyncio
    async def test_pricing_fault_leaves_awaiting_depth_row(self, monitor_env, monkeypatch):
        """A price-oracle fault inside the gate is pre-intent too — the
        row keeps waiting instead of being failed+refunded."""
        from unittest.mock import AsyncMock

        ait = "0x" + "e" * 64
        self._awaiting_row(ait)
        resolve = AsyncMock()
        monkeypatch.setattr(monitor_env, "_resolve_release_failure", resolve)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", self._confirmed(200))

        async def _price_boom(gross):
            raise RuntimeError("price oracle down")

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price_boom)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        assert get_withdrawal_by_ait_tx_hash(ait)["status"] == "awaiting_depth"
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pre_intent_release_fault_leaves_pending_row(self, monitor_env, monkeypatch):
        """The gate CAS'd the row to 'pending', then the release attempt
        died before persisting an intent (gas oracle down) — the row must
        stay 'pending' for the pending-release drain, not fail+refund."""
        from unittest.mock import AsyncMock

        from wallet_app.bridge.bridge_db import update_withdrawal_status

        ait = "0x" + "d" * 64
        self._awaiting_row(ait)
        resolve = AsyncMock()
        monkeypatch.setattr(monitor_env, "_resolve_release_failure", resolve)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", self._confirmed(200))

        async def _price(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        async def _release_no_intent(wid, h, addr, amt, **kw):
            raise RuntimeError("gas oracle down")

        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release_no_intent)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        row = get_withdrawal_by_ait_tx_hash(ait)
        assert row["status"] == "pending"  # priced + CAS'd, awaiting retry
        assert row["release_nonce"] is None and not row["eth_tx_hash"]
        resolve.assert_not_awaited()

        # The pending-release drain owns the retry once the fault clears.
        released = []

        async def _release_ok(wid, h, addr, amt, **kw):
            released.append(h)
            update_withdrawal_status(h, "releasing", eth_tx_hash="0x" + "cc" * 32, release_nonce=7)
            return "0x" + "cc" * 32

        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release_ok)
        await monitor_env._drain_pending_releases()
        assert released == [ait]

    @pytest.mark.asyncio
    async def test_post_intent_failure_still_reaches_resolver(self, monitor_env, monkeypatch):
        """Control: once the intent persisted (nonce + deterministic hash),
        a broadcast failure legitimately reaches _resolve_release_failure —
        the on-chain verifier owns the outcome from there."""
        from unittest.mock import AsyncMock

        from wallet_app.bridge.bridge_db import update_withdrawal_status

        ait = "0x" + "c" * 64
        self._awaiting_row(ait)
        resolve = AsyncMock()
        monkeypatch.setattr(monitor_env, "_resolve_release_failure", resolve)
        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", self._confirmed(200))

        async def _price(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        async def _release_post_intent(wid, h, addr, amt, **kw):
            update_withdrawal_status(h, "releasing", eth_tx_hash="0x" + "cc" * 32, release_nonce=7)
            raise RuntimeError("broadcast dropped")

        monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", _release_post_intent)

        drained = await monitor_env._drain_awaiting_depth(200)
        assert drained["still_waiting"] == 1
        resolve.assert_awaited_once()
        assert resolve.await_args.args[0] == ait


class TestPreIntentReleaseFailures:
    """#3328: a transient pre-intent failure (gas/estimate RPC, balance
    read, release key, flock) must never reach the not-sent resolver —
    the row stays open and a later poll retries the release."""

    def _wire_real_release(self, monitor_env, monkeypatch, head=100):
        """Poll wiring like TestWithdrawSealDepth._wire_poll but keeps the
        REAL _release_eth_for_withdrawal — the failure under test lives
        inside it."""
        monkeypatch.setattr(monitor_env, "BRIDGE_ENABLED", True)
        monkeypatch.setattr(monitor_env, "WITHDRAW_ENABLED", True)
        monkeypatch.setattr(monitor_env, "WITHDRAW_SEAL_DEPTH", 3)

        async def _resume():
            return {"completed": 0, "failed": 0, "parked": 0, "still_open": 0}

        async def _head():
            return head

        monkeypatch.setattr(monitor_env, "_resume_unfinished_releases", _resume)
        monkeypatch.setattr(monitor_env, "_fetch_chain_head_height", _head)

        async def _price(gross):
            return {"amount_eth": Decimal("0.001"), "fee_ait": Decimal("0.05"), "net_ait": gross - Decimal("0.05")}

        monkeypatch.setattr(monitor_env, "calculate_eth_amount", _price)

        async def _canonical(h):
            return {"block_height": 50, "block_hash": "0x" + "ab" * 32, "status": "confirmed"}

        monkeypatch.setattr(monitor_env, "_fetch_withdraw_tx", _canonical)

        async def _fetch(before_id=None):
            if before_id is None:
                return [
                    {
                        "transaction_id": 1,
                        "tx_hash": "0x" + "01" * 32,
                        "hash": "0x" + "01" * 32,
                        "block_height": 50,
                        "block_hash": "0x" + "ab" * 32,
                        "status": "confirmed",
                        "sender": "0x" + "11" * 20,
                        "from": "0x" + "11" * 20,
                        "payload": {"eth_address": "0x" + "22" * 20},
                        "value": 10**18,
                        "type": "BRIDGE_WITHDRAW",
                    }
                ]
            return []

        monkeypatch.setattr(monitor_env, "get_bridge_withdraw_transactions", _fetch)

    @pytest.mark.asyncio
    async def test_transient_gas_rpc_leaves_row_pending_for_retry(self, monitor_env, monkeypatch):
        import httpx

        self._wire_real_release(monitor_env, monkeypatch)

        async def _coro(value):
            return value

        monkeypatch.setattr(monitor_env, "_eth_balance", lambda address: asyncio.ensure_future(_coro(Decimal("0.1"))))

        async def _gas_down():
            raise httpx.ConnectError("rpc down")

        monkeypatch.setattr(monitor_env, "_eth_gas_price", _gas_down)

        resolved = []

        async def _resolve_spy(*args, **kwargs):
            resolved.append(args)

        monkeypatch.setattr(monitor_env, "_resolve_release_failure", _resolve_spy)

        await monitor_env.poll_withdrawals_once()
        row = get_withdrawal_by_ait_tx_hash("0x" + "01" * 32)
        # Pre-intent failure: the row stays 'pending' — ledgered, never
        # refunded, never resolved as not_sent.
        assert row["status"] == "pending"
        assert not row["eth_tx_hash"] and row["release_nonce"] is None
        assert not row["refund_tx_hash"]
        assert resolved == []

        # RPC heals — the pending-release drain retries and releases.
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))

        async def _nonce(address):
            return 7

        async def _broadcast(raw):
            return "0x" + "ee" * 32

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        await monitor_env.poll_withdrawals_once()
        row = get_withdrawal_by_ait_tx_hash("0x" + "01" * 32)
        assert row["status"] == "releasing"
        assert row["eth_tx_hash"]

    @pytest.mark.asyncio
    async def test_low_float_parks_insufficient_reserve_and_drains(self, monitor_env, monkeypatch):
        self._wire_real_release(monitor_env, monkeypatch)

        async def _coro(value):
            return value

        # Float passes the payout-fraction cap (0.001 <= 0.004*0.5) but not
        # the reserve floor: required = 0.001 + gas ~= 0.0011 and
        # available - required = 0.0029 < ETH_WITHDRAW_MIN_RESERVE 0.005.
        monkeypatch.setattr(monitor_env, "_eth_balance", lambda address: asyncio.ensure_future(_coro(Decimal("0.004"))))
        monkeypatch.setattr(monitor_env, "_eth_gas_price", lambda: asyncio.ensure_future(_coro(1_000_000_000)))

        await monitor_env.poll_withdrawals_once()
        row = get_withdrawal_by_ait_tx_hash("0x" + "01" * 32)
        assert row["status"] == "insufficient_reserve"
        assert "insufficient ETH reserve" in (row["error"] or "")

        # The pending-release drain picks the parked row up once the
        # float recovers.
        monkeypatch.setattr(monitor_env, "_eth_balance", lambda address: asyncio.ensure_future(_coro(Decimal("0.1"))))

        async def _nonce(address):
            return 7

        async def _broadcast(raw):
            return "0x" + "ee" * 32

        monkeypatch.setattr(monitor_env, "_eth_nonce", _nonce)
        monkeypatch.setattr(monitor_env, "_broadcast_release_tx", _broadcast)

        await monitor_env.poll_withdrawals_once()
        row = get_withdrawal_by_ait_tx_hash("0x" + "01" * 32)
        assert row["status"] == "releasing"
        assert row["eth_tx_hash"]


class TestRefundIntentPersist:
    """#3330: the deterministic refund envelope hash persists BEFORE
    broadcast; a chain_probe adopts an existing refund instead of
    double-paying."""

    @pytest.mark.asyncio
    async def test_intent_hash_persisted_when_submit_fails(self, monitor_env, seed_withdrawal, monkeypatch):
        import wallet_app.bridge.bridge_db as bridge_db

        bridge_db.update_withdrawal_status(seed_withdrawal, "failed", error="refund failed: rpc down")

        monkeypatch.setattr(monitor_env, "_refund_nonce", lambda: _coro_value(5))
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")

        def _post(json_payload):
            return _FakeHttpResp({"detail": "node error"}, status_code=500)

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient({("POST", "/rpc/transaction"): _post})

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)

        await monitor_env._refund_withdrawal(
            ait_tx_hash=seed_withdrawal,
            user="0x1111111111111111111111111111111111111111",
            gross_ait=Decimal("10"),
            reason="release failed",
            expected_statuses={"failed"},
        )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        # 'failed' keeps the persisted intent hash — refund-retry can now
        # prove on chain whether the refund exists instead of paying twice.
        assert record["status"] == "failed"
        assert record["refund_tx_hash"] is not None
        assert record["refund_tx_hash"].startswith("0x") and len(record["refund_tx_hash"]) == 66
        assert "refund failed" in (record["error"] or "")

    @pytest.mark.asyncio
    async def test_chain_probe_adopts_existing_refund(self, monitor_env, seed_withdrawal, monkeypatch):
        import wallet_app.bridge.bridge_db as bridge_db

        bridge_db.update_withdrawal_status(seed_withdrawal, "failed", error="refund failed: rpc down")

        async def _no_submit(*args, **kwargs):
            raise AssertionError("must not submit — refund already on chain")

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _no_submit)

        async def _probe():
            # #5109 probe contract: (hash, sealed) — this pin models the
            # sealed case, the one shape that adopts as 'refunded'
            return ("0x" + "77" * 32, True)

        await monitor_env._refund_withdrawal(
            ait_tx_hash=seed_withdrawal,
            user="0x1111111111111111111111111111111111111111",
            gross_ait=Decimal("10"),
            reason="operator refund-retry",
            expected_statuses={"failed"},
            chain_probe=_probe,
        )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] == "refunded"
        assert record["refund_tx_hash"] == "0x" + "77" * 32

    @pytest.mark.asyncio
    async def test_chain_probe_pooled_refund_adopts_as_intent_not_refunded(self, monitor_env, seed_withdrawal, monkeypatch):
        """#5109: a merely POOLED probe hit is not payment — the row adopts
        it as its refund intent and stays in the resume list; 'refunded'
        remains the seal's exclusive word."""
        import wallet_app.bridge.bridge_db as bridge_db

        bridge_db.update_withdrawal_status(seed_withdrawal, "failed", error="refund failed: rpc down")

        async def _no_submit(*args, **kwargs):
            raise AssertionError("must not submit — refund already on chain")

        monkeypatch.setattr(monitor_env, "_submit_bridge_refund", _no_submit)

        async def _probe():
            return ("0x" + "78" * 32, False)

        await monitor_env._refund_withdrawal(
            ait_tx_hash=seed_withdrawal,
            user="0x1111111111111111111111111111111111111111",
            gross_ait=Decimal("10"),
            reason="operator refund-retry",
            expected_statuses={"failed"},
            chain_probe=_probe,
        )

        record = get_withdrawal_by_ait_tx_hash(seed_withdrawal)
        assert record["status"] != "refunded"
        assert record["refund_tx_hash"] == "0x" + "78" * 32

    @pytest.mark.asyncio
    async def test_intent_cas_loss_aborts_broadcast(self, monitor_env, monkeypatch):
        posts = []

        def _post(json_payload):
            posts.append(dict(json_payload))
            return _FakeHttpResp({"transaction_hash": "0x" + "ee" * 32})

        monkeypatch.setattr(monitor_env, "_refund_nonce", lambda: _coro_value(5))
        monkeypatch.setattr(monitor_env, "resolve_chain_id", lambda: "test-chain")

        def _factory(timeout=None, **kwargs):
            return _FakeHttpClient({("POST", "/rpc/transaction"): _post})

        monkeypatch.setattr(monitor_env.httpx, "AsyncClient", _factory)

        with pytest.raises(RuntimeError, match="intent"):
            await monitor_env._submit_bridge_refund("0x" + "22" * 20, Decimal("1"), on_intent=lambda h, env: False)
        assert posts == []


class TestUnresolvableLogOnce:
    """#3332: an unresolvable row reports ERROR once per process, then
    stays at debug — the resume pass must not spam every poll."""

    @pytest.mark.asyncio
    async def test_nonce_consumed_errors_once_then_quiet(self, monitor_env, monkeypatch, caplog):
        row = {
            "ait_tx_hash": "0x" + "77" * 32,
            "eth_tx_hash": "0x" + "88" * 32,
            "release_nonce": 5,
        }

        async def _rpc(method: str, params: list):
            return hex(9)  # latest=9 > nonce=5 -> consumed, every call

        monkeypatch.setattr(monitor_env, "_eth_rpc", _rpc)
        monitor_env._UNRESOLVABLE_LOGGED.clear()

        with caplog.at_level(logging.DEBUG, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            for _ in range(3):
                outcome, reason = await monitor_env._release_nonce_outcome(row)
        assert (outcome, reason) == ("unknown", "nonce_consumed")
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "nonce 5 consumed" in errors[0].getMessage()

    def test_log_unresolvable_dedupes_per_row_and_reason(self, monitor_env, caplog):
        monitor_env._UNRESOLVABLE_LOGGED.clear()
        with caplog.at_level(logging.DEBUG, logger="wallet_app.bridge.bridge_withdraw_monitor"):
            monitor_env._log_unresolvable("0xh1", "nonce_consumed", "first %s", "x")
            monitor_env._log_unresolvable("0xh1", "nonce_consumed", "repeat %s", "x")
            monitor_env._log_unresolvable("0xh1", "verify_error", "other reason %s", "x")
            monitor_env._log_unresolvable("0xh2", "nonce_consumed", "other row %s", "x")
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 3  # first, new reason, new row — the repeat stayed debug


class TestConfirmReleaseAbsence:
    """#3333: the second-endpoint absence proof behind absent_expired."""

    _ROW = {"ait_tx_hash": "0xh", "eth_tx_hash": "0x" + "ab" * 32, "release_nonce": 7}

    @pytest.mark.asyncio
    async def test_unset_verify_url_confirms_nothing(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "")
        assert await monitor_env._confirm_release_absence(self._ROW) is False

    @pytest.mark.asyncio
    async def test_agreeing_absence_confirms(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "http://verify.test")

        async def _rpc_url(url, method, params):
            if method == "eth_getTransactionCount":
                return hex(7)  # nonce 7 still free on both tags
            return None  # no receipt, no tx

        monkeypatch.setattr(monitor_env, "_eth_rpc_url", _rpc_url)
        assert await monitor_env._confirm_release_absence(self._ROW) is True

    @pytest.mark.asyncio
    async def test_visible_tx_on_second_endpoint_refuses(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "http://verify.test")

        async def _rpc_url(url, method, params):
            if method == "eth_getTransactionByHash":
                return {"hash": self._ROW["eth_tx_hash"]}
            if method == "eth_getTransactionCount":
                return hex(7)
            return None

        monkeypatch.setattr(monitor_env, "_eth_rpc_url", _rpc_url)
        assert await monitor_env._confirm_release_absence(self._ROW) is False

    @pytest.mark.asyncio
    async def test_consumed_nonce_on_second_endpoint_refuses(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "http://verify.test")

        async def _rpc_url(url, method, params):
            if method == "eth_getTransactionCount":
                return hex(9)  # latest=9 > recorded nonce 7
            return None

        monkeypatch.setattr(monitor_env, "_eth_rpc_url", _rpc_url)
        assert await monitor_env._confirm_release_absence(self._ROW) is False

    @pytest.mark.asyncio
    async def test_rpc_error_confirms_nothing(self, monitor_env, monkeypatch):
        monkeypatch.setattr(monitor_env, "ETH_VERIFY_RPC_URL", "http://verify.test")

        async def _rpc_url(url, method, params):
            raise RuntimeError("endpoint down")

        monkeypatch.setattr(monitor_env, "_eth_rpc_url", _rpc_url)
        assert await monitor_env._confirm_release_absence(self._ROW) is False
