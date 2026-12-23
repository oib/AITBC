"""#5157 AUDIT-BM-REJECTED-PAYOUT-HELD-1 — rejected payouts are not in flight.

The defect: the node records a proposer-refused transaction with
``status='rejected'`` and ``block_height=None`` (terminal — no value moved,
the nonce is unconsumed), and ``/rpc/transactions`` returns it.
``_classify_ref_match`` answers ``in_flight`` for every height-less row
before looking at the status, so a rejected payout carrying the deposit
reference holds the deposit in deferral forever — never paid, no alert.
On hub, where mempool transactions produce no rows at all, EVERY
height-less row is a rejected one: ``in_flight`` can only ever match a
refused payout.

The fix (auditor-directed): a height-less row whose status is ``rejected``
is no value in motion — invisible to the scan exactly like a sealed
failure. Height-less rows with any other status stay ``in_flight`` (the
conservative reading for semantics other chains may yet produce), and a
deposit held by a genuinely persistent in-flight verdict now raises a
critical alert after a horizon — the auditor's second leg.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import (
    BridgeDepositStatus,
    get_deposit,
)

PAYOUT = "0x" + "b" * 40
RECIPIENT = "0x" + "d" * 40
DEP = "0xdepDDD" + "0" * 56


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", PAYOUT)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.setenv("AITBC_CHAIN_ID", "bc-test")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._db_path = db_path
    return m


def _chain_tx(tx_id, *, deposit_ref=None, recipient=RECIPIENT, status="confirmed", sealed=True):
    payload = {"amount": 999}
    if deposit_ref is not None:
        payload["deposit"] = deposit_ref
    return {
        "transaction_id": tx_id,
        "tx_hash": f"0xchain{tx_id:058x}",
        "nonce": tx_id,
        "block_height": 1000 + tx_id if sealed else None,
        "status": status,
        "type": "TRANSFER",
        "sender": PAYOUT,
        "recipient": recipient,
        "value": 999,
        "fee": 360000,
        "payload": payload,
    }


class _Resp:
    def __init__(self, rows, status_code=200):
        self.status_code = status_code
        self._rows = rows

    def json(self):
        return self._rows

    @property
    def text(self):
        return str(self._rows)


def _scan_http(rows):
    def fake_get(url, params=None, timeout=None, **kw):
        if "rpc/transactions" in str(url):
            return _Resp(list(rows))
        return _Resp([], status_code=404)

    return fake_get


def _drive_first_sight(monitor, dep_hash=DEP, scan_rows=()):
    with (
        patch.object(monitor, "parse_ait_recipient", return_value=RECIPIENT),
        patch.object(monitor, "_compute_amount_and_gate", return_value=(Decimal("10"), "3000", "0.5")),
        patch.object(monitor, "_payout_in_flight", return_value=False),
        patch.object(monitor, "_head_height", return_value=100),
        patch.object(monitor, "_build_signed_transfer", return_value={"type": "TRANSFER", "nonce": 1}) as build,
        patch.object(monitor, "_post_signed_tx", return_value="0xposted") as post,
        patch.object(monitor, "_payout_wallet_balance", return_value=10**30),
        patch.object(monitor, "_record_exchange_prepay", return_value=False),
        patch("httpx.Client.get", side_effect=_scan_http(list(scan_rows))),
    ):
        monitor.process_deposit(dep_hash, "0xfrom", Decimal("0.01"), "0xdata")
    return build, post


class TestRejectedIsNotInFlight:
    def test_p1_rejected_unsealed_payout_does_not_hold_the_deposit(self, monitor):
        """The auditor's exact repro: the payout was rejected by the
        proposer (status rejected, no block height — terminal, no value
        moved, nonce unconsumed) and the scan still carries the reference
        match. The deposit must be paid on the next pass — not held."""
        rows = [_chain_tx(7, deposit_ref=DEP, status="rejected", sealed=False)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.SUBMITTED.value, (
            f"deposit held by a rejected payout — no value is in motion: {dep and dep['status']} — "
            f"{dep and dep['error_message']}"
        )
        assert post.call_count == 1, "exactly one payout must be constructed and posted"

    def test_p2_sealed_payment_still_adopts(self, monitor):
        """Regression control: the sealed-proof adoption path (#5091) is
        untouched — a confirmed sealed payout carrying the reference adopts
        the deposit, never re-pays."""
        rows = [_chain_tx(7, deposit_ref=DEP)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        assert post.call_count == 0
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.COMPLETED.value

    def test_p3_unsealed_non_rejected_row_still_defers(self, monitor):
        """Scope control: a height-less row with any OTHER status (mempool
        semantics other nodes may yet produce) stays money-possibly-in-
        motion — the deposit defers. Only the terminal rejected record is
        reclassified, nothing else."""
        rows = [_chain_tx(7, deposit_ref=DEP, status="pending", sealed=False)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        assert post.call_count == 0, "an unsealed non-rejected match must still hold construction"
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.PENDING_RETRY.value, (
            f"expected the in-flight deferral, got {dep and dep['status']}"
        )

    def test_p6_rejected_row_for_another_deposit_is_irrelevant(self, monitor):
        """Match criteria unchanged: a rejected row carrying a DIFFERENT
        deposit's reference neither holds nor pays this deposit — it simply
        pays through the clean-scan path."""
        rows = [_chain_tx(7, deposit_ref="0xother" + "0" * 52, status="rejected", sealed=False)]
        build, post = _drive_first_sight(monitor, scan_rows=rows)
        dep = get_deposit(DEP)
        assert dep is not None and dep["status"] == BridgeDepositStatus.SUBMITTED.value
        assert post.call_count == 1


class TestInFlightAlert:
    def _drive_intercept(self, monitor, scan_rows):
        """One intercept pass for DEP with the scan serving scan_rows."""
        with patch("httpx.Client.get", side_effect=_scan_http(list(scan_rows))):
            return monitor._chain_dedup_intercept(DEP, RECIPIENT, ait_amount="10")

    def test_p4_persistent_in_flight_raises_alert_after_horizon(self, monitor, caplog):
        """The auditor's second leg: a deposit held pass after pass by a
        genuinely unsealed row must not wait silently forever — after the
        horizon a critical alert names it."""
        import logging

        rows = [_chain_tx(7, deposit_ref=DEP, status="pending", sealed=False)]
        horizon = getattr(monitor, "inflight_alert_seconds", 3600)
        clock = [1000.0]
        with patch("bridge_monitor.runtime.time.monotonic", side_effect=lambda: clock[0]):
            with caplog.at_level(logging.CRITICAL):
                self._drive_intercept(monitor, rows)  # first sight — onset
                clock[0] += horizon + 1  # beyond the horizon
                self._drive_intercept(monitor, rows)  # still held
        alerts = [r for r in caplog.records if r.levelno >= logging.CRITICAL and DEP in r.getMessage()]
        assert alerts, "a deposit held beyond the horizon by an unsealed row raised no critical alert"

    def test_p5_no_alert_before_the_horizon(self, monitor, caplog):
        """The horizon's other side: ordinary in-flight waits resolve in
        mempool time — alert noise on the first sighting would cry wolf."""
        import logging

        rows = [_chain_tx(7, deposit_ref=DEP, status="pending", sealed=False)]
        clock = [1000.0]
        with patch("bridge_monitor.runtime.time.monotonic", side_effect=lambda: clock[0]):
            with caplog.at_level(logging.CRITICAL):
                self._drive_intercept(monitor, rows)
                clock[0] += 60
                self._drive_intercept(monitor, rows)
        alerts = [r for r in caplog.records if r.levelno >= logging.CRITICAL and "unsealed" in r.getMessage().lower()]
        assert not alerts, f"alert fired inside the ordinary wait window: {[a.getMessage() for a in alerts]}"

    def test_p7_alert_state_clears_when_the_wait_resolves(self, monitor, caplog):
        """A resolved wait must not alert retroactively nor leak onset
        state: once the scan no longer shows the row, the track resets —
        a later independent wait starts a fresh horizon."""
        import logging

        rows = [_chain_tx(7, deposit_ref=DEP, status="pending", sealed=False)]
        horizon = getattr(monitor, "inflight_alert_seconds", 3600)
        clock = [1000.0]
        with patch("bridge_monitor.runtime.time.monotonic", side_effect=lambda: clock[0]):
            with caplog.at_level(logging.CRITICAL):
                self._drive_intercept(monitor, rows)
                clock[0] += horizon + 1
                self._drive_intercept(monitor, rows)  # fires here
                caplog.clear()
                self._drive_intercept(monitor, [])  # resolved — scan clean
                self._drive_intercept(monitor, rows)  # a NEW wait begins — onset resets
        alerts = [r for r in caplog.records if r.levelno >= logging.CRITICAL]
        assert not alerts, "onset state leaked across a resolved wait — the new wait inherited the old clock"
