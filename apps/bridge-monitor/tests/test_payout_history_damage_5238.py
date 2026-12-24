"""#5238 AUDIT-BRIDGE-PAYOUT-HISTORY-REPAIRED-SILENTLY-1 — a damaged payout
account history must survive the restart, alarmed, with the scan stopped.

The defect: _publish_payout_account_state rebuilt a corrupt
payout_account_history from just the legacy key and the configured account
at every service start. The dedup scan's own fail-closed (unparseable
history -> None -> inconclusive -> never pay) is correct machinery — but
the publish ran first and repaired the corruption away, so the scan found
a valid SHORTENED list: every older account invisible, a payment sealed
from one of them payable a second time.

The fix (auditor direction): keep the damaged entry, raise an alarm, let
the scan stay stopped until an operator has looked. Done when: a test with
a damaged list and a restart still has the scan stopped.
"""

import json
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor
from bridge_monitor.storage import get_monitor_state, set_monitor_state

OLD = "0x" + "e" * 40  # a retired payout account the damaged list still names
NEW = "0x" + "b" * 40  # the configured account


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", NEW)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    monkeypatch.setenv("AITBC_CHAIN_ID", "bc-test")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._db_path = db_path
    return m


def _seed_damaged(monitor, damaged_bytes='[{"corrupt json — truncated'):
    set_monitor_state("payout_account_history", damaged_bytes)
    set_monitor_state("payout_account", OLD)


# --- p1: the done-when — damaged list + restart: the scan stays stopped ----


def test_p1_damaged_history_restart_scan_stays_stopped(monitor):
    """Pre-fix this is the defect verbatim: the publish rebuilds the list,
    the scan then reads a VALID shortened one and answers accounts instead
    of None — the scan-stop the damage demanded is silently lifted."""
    _seed_damaged(monitor)
    monitor._publish_payout_account_state()  # the restart
    assert monitor._dedup_scan_accounts() is None, (
        "a damaged payout_account_history must keep the scan stopped — "
        "the publish must not repair it into a shortened valid list"
    )


# --- p2: the damaged bytes survive the restart untouched -------------------


def test_p2_damaged_bytes_preserved(monitor):
    damaged = '[{"corrupt json — truncated'
    _seed_damaged(monitor, damaged)
    monitor._publish_payout_account_state()
    assert get_monitor_state("payout_account_history") == damaged, (
        "the damage is the evidence an operator must look at — rewriting it destroys exactly what the alarm points at"
    )


# --- p3: the restart raises the alarm --------------------------------------


def test_p3_alarm_raised(monitor, caplog):
    _seed_damaged(monitor)
    monitor._float_alert_last.clear()  # a fresh service start has no throttle state
    import logging

    with caplog.at_level(logging.CRITICAL):
        monitor._publish_payout_account_state()
    crit = [r for r in caplog.records if r.levelno >= logging.CRITICAL and "payout_account_history" in r.getMessage()]
    assert crit, "a damaged payout history must page — silently shortening it is how the defect hid"


# --- p4: control — a valid history still publishes and scans normally ------


def test_p4_valid_history_untouched_control(monitor):
    set_monitor_state("payout_account_history", json.dumps([OLD]))
    set_monitor_state("payout_account", OLD)
    monitor._publish_payout_account_state()
    accounts = monitor._dedup_scan_accounts()
    assert accounts is not None
    assert OLD in accounts and NEW in accounts
    history = json.loads(get_monitor_state("payout_account_history"))
    assert OLD in history and NEW in history, "the #5156 append behavior is unchanged for a healthy list"


# --- p5: control — a fresh ledger bootstraps, absence is not damage --------


def test_p5_absent_key_bootstraps_control(monitor):
    assert get_monitor_state("payout_account_history") is None
    monitor._publish_payout_account_state()
    accounts = monitor._dedup_scan_accounts()
    assert accounts is not None and NEW in accounts, "a fresh ledger has nothing to lose — the bootstrap must still run"


# --- p6: parseable-but-not-a-list is damage too ----------------------------


def test_p6_non_list_json_is_damage(monitor):
    _seed_damaged(monitor, '{"not": "a list"}')
    monitor._publish_payout_account_state()
    assert monitor._dedup_scan_accounts() is None
    assert get_monitor_state("payout_account_history") == '{"not": "a list"}'


# --- p7: the nonce-sharing legacy key still publishes under damage ---------


def test_p7_legacy_key_still_published(monitor):
    """The scan-stop must not cost the #2831 nonce-sharing signal — the
    legacy key publish is orthogonal to the damaged history."""
    _seed_damaged(monitor)
    monitor._publish_payout_account_state()
    assert get_monitor_state("payout_account") == NEW, (
        "the configured account still publishes to the legacy key — only the damaged history is left alone"
    )
