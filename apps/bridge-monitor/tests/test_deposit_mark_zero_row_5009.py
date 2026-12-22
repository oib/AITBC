"""#5009 pins — a process_deposit exception raised before the ledger row
exists must not skip the deposit for good.

AUDIT-BM-DEPOSIT-SKIPPED-NO-ROW-1: the first ledger read, the price step
and create_deposit can each raise before a row exists. _mark_for_retry
then updated zero rows and reported no failure, the scan cursor advanced,
and the inflow was never scanned again — no row, no alert. The fix makes
the zero-row mark report failure, and _safe_process_deposit treats it
exactly like a raising mark: hold the block cursor and alert, so the next
poll rescans the deposit.
"""

import os
import sqlite3
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor import main as M  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402
from bridge_monitor.storage import canon_tx_hash, create_deposit, get_cursor, get_deposit, set_cursor  # noqa: E402

H = "0x" + "ab" * 32


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    """BridgeMonitor with temp DB and stubbed external deps (same shape as
    the fixture in test_bridge_monitor.py)."""
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")

    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    return m


def _raise_once(real, exc):
    """Call wrapper: raises exc on the first call, delegates after."""
    state = {"n": 0}

    def wrapped(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise exc
        return real(*a, **k)

    return wrapped


def _chain(monitor, value=10**18):
    """Eth RPC mock: head 100, one deposit tx in block 97."""
    tx = MagicMock()
    data = {
        "to": monitor.bridge_eth_address,
        "value": value,
        "from": "0x" + "1" * 40,
        "input": "0x" + "2" * 40,
    }
    tx.get.side_effect = lambda k, dv="": data.get(k, dv)
    tx.hash.hex.return_value = H
    rpc = MagicMock()
    w3 = rpc._get_web3.return_value
    w3.eth.block_number = 100
    w3.eth.get_block.side_effect = lambda n, **k: {"transactions": [tx] if n == 97 else []}
    return rpc


def _happy_path_stubs(monitor):
    """Deterministic deposit flow: fixed price, no payout in flight,
    payout submit declined so the recovered row lands in PENDING_RETRY."""
    monitor._compute_amount_and_gate = lambda *a: (Decimal(5), None, None)
    monitor._payout_in_flight = lambda: False
    monitor._submit_payout = lambda *a, **k: False


@pytest.mark.parametrize("where", ["read", "price", "create"])
def test_zero_row_mark_holds_cursor_and_alerts(monitor, monkeypatch, caplog, where):
    """Each pre-row failure point: first poll must hold the cursor and
    alert; once the transient clears the deposit is processed normally."""
    _happy_path_stubs(monitor)
    exc = sqlite3.OperationalError("database is locked")
    if where == "read":
        monkeypatch.setattr(M, "get_deposit", _raise_once(M.get_deposit, exc))
    elif where == "create":
        monkeypatch.setattr(M, "create_deposit", _raise_once(M.create_deposit, exc))
    else:  # price — the gate step itself raises before any row exists
        real_gate = monitor._compute_amount_and_gate
        monitor._compute_amount_and_gate = _raise_once(real_gate, RuntimeError("oracle exploded"))

    set_cursor("last_processed_block", 96)
    with patch.object(monitor, "eth_rpc", _chain(monitor)):
        monitor.poll_ethereum()

        # The deposit hit the pre-row failure: cursor held at 96, alert out,
        # and no row fabricated by the retry mark.
        assert get_cursor("last_processed_block") == 96
        assert get_deposit(canon_tx_hash(H)) is None
        alerts = [r.getMessage() for r in caplog.records if "ALERT" in r.getMessage()]
        assert any(canon_tx_hash(H) in m or H in m for m in alerts), alerts

        # Transient cleared: the rescan processes the deposit for real.
        monitor.poll_ethereum()
        assert get_cursor("last_processed_block") == 97
        row = get_deposit(canon_tx_hash(H))
        assert row is not None
        assert row["status"] == "pending_retry"


def test_error_after_row_created_still_advances_cursor(monitor):
    """Control: an exception once the row exists is queued by the retry
    mark, so the cursor advances — only the zero-row case holds it."""
    _happy_path_stubs(monitor)
    monitor._submit_payout = _raise_once(lambda *a, **k: False, RuntimeError("payout blew up"))

    set_cursor("last_processed_block", 96)
    with patch.object(monitor, "eth_rpc", _chain(monitor)):
        monitor.poll_ethereum()

    assert get_cursor("last_processed_block") == 97
    row = get_deposit(canon_tx_hash(H))
    assert row is not None
    assert row["status"] == "pending_retry"


def test_mark_for_retry_reports_zero_row(monitor):
    """Direct pin: _mark_for_retry must report False when no row was
    updated, True when one was."""
    assert monitor._mark_for_retry("0xno-such-row", "boom") is False

    create_deposit("0xreal-row", "0x" + "1" * 40, "1.0", "0x" + "2" * 40, deposit_address=monitor.bridge_eth_address)
    assert monitor._mark_for_retry("0xreal-row", "boom") is True
