"""#5025 pins — outage deferral must not spend the payout-attempt budget,
and first pricing on the retry path must run the minimum check.

AUDIT-BM-PRICE-OUTAGE-FAILS-DEPOSIT-1: a price or chain-RPC outage of a
little over an hour failed deposits for good — missing prices and payout
build failures went through ``_mark_for_retry``, whose five-attempt budget
(30s/2m/10m/1h backoff) is exhausted in ~72.5 minutes, after which the row
is terminal FAILED even though the cause was environmental. And a deposit
first priced on the retry path never faced the minimum check, so a
below-minimum deposit was paid when prices were missing at first sight.

Done when (audit):

- a two-hour outage leaves deposits ``pending_retry`` and they are paid
  afterwards;
- a below-minimum deposit gets the same result on both paths;
- a genuinely broken row still ends after five attempts.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor  # noqa: E402
from bridge_monitor.storage import (  # noqa: E402
    BridgeDepositStatus,
    create_deposit,
    get_deposit,
    update_deposit,
)

PRICES = (Decimal("3000"), Decimal("3"))  # 0.01 ETH -> 10 AIT
PAST = "2000-01-01T00:00:00+00:00"


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15  # #5091: the chain-dedup scan now gates every payout construction. These
    # tests pin pre-scan behaviors (pricing, serialization, budget, cap) and
    # their harnesses cannot serve realistic full-chain history — a clean
    # chain is the honest default here; the scan itself is pinned end-to-end
    # in test_restored_ledger_repays_5091.py and test_payout_txs_paging_3697.py.
    m._payout_account_txs = lambda need_nonce=None, sender=None: []

    return m


def _due(tx_hash: str) -> None:
    update_deposit(tx_hash, next_retry_at=PAST)


def _rpc_down(m):
    client = MagicMock()
    client.get.side_effect = ConnectionError("chain rpc unreachable")
    m._rpc_http_client = client
    return client


def _rpc_up(m):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"nonce": 7, "balance": 10**15}
    client = MagicMock()
    client.get.return_value = resp
    m._rpc_http_client = client
    return client


def _payable_patches(m):
    return (
        patch.object(m, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 7}),
        patch.object(m, "_post_signed_tx", return_value="0xaittx"),
        patch.object(m, "_head_height", return_value=100),
    )


# ---------------------------------------------------------------------------
# Price outage: deferral is free, recovery pays
# ---------------------------------------------------------------------------


def test_first_sight_price_outage_defers_without_attempt(monitor):
    """Prices missing at first sight -> PENDING_RETRY with the retry budget
    untouched — the outage is environmental, not a row failure."""
    with (
        patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
        patch.object(monitor, "_fetch_fresh_prices", return_value=(None, None)),
    ):
        monitor.process_deposit("0xp1", "0xfrom", Decimal("0.01"), "0xdata")

    dep = get_deposit("0xp1")
    assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
    assert int(dep["retry_count"] or 0) == 0


def test_price_outage_never_exhausts_then_recovers(monitor):
    """The audit's done-when end to end: a price outage spanning far more
    than the old 72.5-minute budget leaves the row pending_retry (zero
    attempts spent), and when prices return the deposit is priced and
    paid."""
    create_deposit("0xp2", "0xfrom", "0.01", "0x" + "d" * 40, deposit_address="0x" + "a" * 40)
    update_deposit("0xp2", status=BridgeDepositStatus.PENDING_RETRY)

    # ten retry rounds of outage — pre-fix the row dies terminal on round 5
    with patch.object(monitor, "_fetch_fresh_prices", return_value=(None, None)):
        for _round in range(10):
            _due("0xp2")
            monitor.process_retry_queue()
            dep = get_deposit("0xp2")
            assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value, f"died on round {_round}"
            assert int(dep["retry_count"] or 0) == 0

    # prices return — first pricing now, then the normal payout path
    build, post, head = _payable_patches(monitor)
    with patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES), build, post, head:
        _due("0xp2")
        monitor.process_retry_queue()

    dep = get_deposit("0xp2")
    assert dep["status"] == BridgeDepositStatus.SUBMITTED.value
    assert Decimal(str(dep["ait_amount"])) == Decimal("10")  # 0.01 ETH * 3000 / 3


# ---------------------------------------------------------------------------
# Chain-RPC outage at payout build: deferral is free, broken rows still burn
# ---------------------------------------------------------------------------


def test_first_sight_build_failure_rpc_down_defers_without_attempt(monitor):
    """The audit's hub shape: fixed ceiling set, cap passes, the build dies
    on an unreachable chain RPC — environmental, no attempt spent."""
    monitor.max_payout_ait = Decimal("100")
    _rpc_down(monitor)
    with (
        patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
        patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES),
        patch.object(monitor, "_build_signed_transfer", return_value=None),
        patch.object(monitor, "_payout_in_flight", return_value=False),
    ):
        monitor.process_deposit("0xr1", "0xfrom", Decimal("0.01"), "0xdata")

    dep = get_deposit("0xr1")
    assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
    assert int(dep["retry_count"] or 0) == 0


def test_retry_build_failure_rpc_down_defers_without_attempt(monitor):
    create_deposit("0xr2", "0xfrom", "0.01", "0x" + "d" * 40, deposit_address="0x" + "a" * 40)
    update_deposit("0xr2", ait_amount="10", status=BridgeDepositStatus.PENDING_RETRY)
    monitor.max_payout_ait = Decimal("100")
    _rpc_down(monitor)
    with (
        patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES),
        patch.object(monitor, "_build_signed_transfer", return_value=None),
        patch.object(monitor, "_payout_in_flight", return_value=False),
    ):
        _due("0xr2")
        monitor.process_retry_queue()

    dep = get_deposit("0xr2")
    assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
    assert int(dep["retry_count"] or 0) == 0


def test_build_failure_rpc_up_consumes_budget(monitor):
    """Behavior-preservation guard: the build fails while the chain RPC
    answers fine — the row/host is genuinely broken, an attempt is spent."""
    monitor.max_payout_ait = Decimal("100")
    _rpc_up(monitor)
    with (
        patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
        patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES),
        patch.object(monitor, "_build_signed_transfer", return_value=None),
        patch.object(monitor, "_payout_in_flight", return_value=False),
    ):
        monitor.process_deposit("0xr3", "0xfrom", Decimal("0.01"), "0xdata")

    dep = get_deposit("0xr3")
    assert dep["status"] == BridgeDepositStatus.PENDING_RETRY.value
    assert int(dep["retry_count"] or 0) == 1


def test_genuinely_broken_row_still_fails_after_five(monitor):
    """Done-when 3: a row whose build keeps failing with the RPC up burns
    its five attempts and ends terminal FAILED — only environmental causes
    are free."""
    create_deposit("0xr4", "0xfrom", "0.01", "0x" + "d" * 40, deposit_address="0x" + "a" * 40)
    update_deposit("0xr4", ait_amount="10", status=BridgeDepositStatus.PENDING_RETRY)
    monitor.max_payout_ait = Decimal("100")
    _rpc_up(monitor)
    with (
        patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES),
        patch.object(monitor, "_build_signed_transfer", return_value=None),
        patch.object(monitor, "_payout_in_flight", return_value=False),
    ):
        for _ in range(5):
            _due("0xr4")
            monitor.process_retry_queue()

    dep = get_deposit("0xr4")
    assert dep["status"] == BridgeDepositStatus.FAILED.value
    assert int(dep["retry_count"]) == 5


# ---------------------------------------------------------------------------
# Minimum check on retry first-pricing
# ---------------------------------------------------------------------------


def test_retry_first_pricing_below_minimum_fails(monitor):
    """A deposit first seen during the outage is priced for the first time
    on the retry path — the same minimum check as first sight must run:
    0.1 AIT against a 1 AIT minimum is rejected, not paid."""
    create_deposit("0xm1", "0xfrom", "0.0001", "0x" + "d" * 40, deposit_address="0x" + "a" * 40)
    update_deposit("0xm1", status=BridgeDepositStatus.PENDING_RETRY)  # amount_ait stays '0' — never priced
    build, post, head = _payable_patches(monitor)
    with patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES), build as b, post as p, head:
        _due("0xm1")
        monitor.process_retry_queue()

    b.assert_not_called()
    p.assert_not_called()
    dep = get_deposit("0xm1")
    assert dep["status"] == BridgeDepositStatus.FAILED.value
    assert "below minimum" in (dep["error_message"] or "")


def test_below_minimum_same_result_first_sight(monitor):
    """Parity control: first sight rejects the same deposit the same way."""
    with (
        patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
        patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES),
    ):
        monitor.process_deposit("0xm2", "0xfrom", Decimal("0.0001"), "0xdata")

    dep = get_deposit("0xm2")
    assert dep["status"] == BridgeDepositStatus.FAILED.value
    assert "below minimum" in (dep["error_message"] or "")


def test_retry_first_pricing_above_minimum_proceeds(monitor):
    """Guard: the minimum gate must not eat payable rows — first pricing at
    10 AIT proceeds to the payout build."""
    create_deposit("0xm3", "0xfrom", "0.01", "0x" + "d" * 40, deposit_address="0x" + "a" * 40)
    update_deposit("0xm3", status=BridgeDepositStatus.PENDING_RETRY)
    build, post, head = _payable_patches(monitor)
    with patch.object(monitor, "_fetch_fresh_prices", return_value=PRICES), build, post, head:
        _due("0xm3")
        monitor.process_retry_queue()

    dep = get_deposit("0xm3")
    assert dep["status"] == BridgeDepositStatus.SUBMITTED.value
    assert Decimal(str(dep["ait_amount"])) == Decimal("10")


def test_outage_defers_raise_one_throttled_alert(monitor, caplog):
    """The audit's 'one throttled alert': two deposits deferring inside the
    same outage window raise exactly one CRITICAL for the outage cause —
    the alert covers the outage, not every deposit caught in it."""
    import logging

    with (
        patch.object(monitor, "parse_ait_recipient", return_value="0x" + "d" * 40),
        patch.object(monitor, "_fetch_fresh_prices", return_value=(None, None)),
    ):
        with caplog.at_level(logging.CRITICAL):
            monitor.process_deposit("0xa1", "0xfrom", Decimal("0.01"), "0xdata")
            monitor.process_deposit("0xa2", "0xfrom", Decimal("0.01"), "0xdata")

    rows = [r for r in caplog.records if r.levelno >= logging.CRITICAL]
    assert len(rows) == 1
    assert "0xa1" in rows[0].getMessage() or "0xa2" in rows[0].getMessage()
