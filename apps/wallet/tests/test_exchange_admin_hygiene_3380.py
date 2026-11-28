"""Pins for #3380 (AUDIT-WALLET-EXCHANGE-ADMIN-DB-HYGIENE-1).

Six exchange admin/DB hygiene defects, one pin each:

1. ``error`` could never be cleared — ``error = COALESCE(?, error)`` kept
   the last error on a recovered/settled row forever. ``clear_error`` is
   the explicit clear; clean-terminal writes ('settled'/'refunded') use it.
2. ``exchange_settlement_admin list`` truncated at 500 rows per status
   silently — now fetches 501 and prints a TRUNCATED marker.
3. ``find_exchange_settlements`` matched ``lock_tx_hash`` case-exactly
   while trade rows store the exchange's lowercase form and order_refund
   rows the RPC wire spelling — now case-insensitive and 0x-tolerant.
4. Read-only admin verbs ran ``init_db`` DDL as root against the live
   ledger — now only the mutating verbs do.
5. ``start_exchange_settlement_monitoring`` had a dead thread fallback
   that would run the lane on a second event loop where the module
   asyncio locks give no exclusion — deleted.
6. ``expected_statuses={}`` silently disabled the CAS — now ValueError.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

import wallet_app.bridge.bridge_db as bridge_db
import wallet_app.bridge.exchange_settlement_admin as admin
import wallet_app.bridge.exchange_settlement_driver as driver
import wallet_app.bridge.exchange_settlement_monitor as exch_mon

BUYER = "0x" + "11" * 20
SELLER = "0x" + "22" * 20
LOCK_HASH = "0x" + "ab" * 32


def _insert(**over):
    args = {
        "kind": "trade",
        "ref_id": 1,
        "buy_order_id": 10,
        "sell_order_id": 20,
        "buyer_address": BUYER,
        "seller_address": SELLER,
        "seller_eth_address": "0x" + "44" * 20,
        "amount_ait": Decimal("5"),
        "eth_amount": Decimal("0.0005"),
        "fee_ait": Decimal("0.01"),
        "lock_tx_hash": LOCK_HASH,
    }
    args.update(over)
    return bridge_db.insert_exchange_settlement(args.pop("kind"), args.pop("ref_id"), **args)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setattr(bridge_db, "DB_PATH", db_path)
    bridge_db.init_db()
    return db_path


def _by_id(settlement_id):
    conn = sqlite3.connect(bridge_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM exchange_settlements WHERE id = ?", (settlement_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# --- 1. explicit error clear -------------------------------------------------


def test_clear_error_empties_error_field(ledger):
    sid = _insert()
    bridge_db.update_exchange_settlement(sid, "needs_review_sweep", error="sweep verdict: unmatched outflow")
    assert _by_id(sid)["error"]

    ok = bridge_db.update_exchange_settlement(sid, "settling", expected_statuses={"needs_review_sweep"}, clear_error=True)
    assert ok
    assert _by_id(sid)["error"] is None


def test_clear_error_and_error_are_mutually_exclusive(ledger):
    sid = _insert()
    with pytest.raises(ValueError, match="mutually exclusive"):
        bridge_db.update_exchange_settlement(sid, "settling", error="x", clear_error=True)


def test_error_still_coalesces_without_clear(ledger):
    sid = _insert()
    bridge_db.update_exchange_settlement(sid, "needs_review_sweep", error="first")
    bridge_db.update_exchange_settlement(sid, "settling", expected_statuses={"needs_review_sweep"})
    # No clear requested: the recorded error survives (COALESCE semantics).
    assert _by_id(sid)["error"] == "first"


@pytest.mark.asyncio
async def test_clean_terminal_write_clears_stale_error(monkeypatch):
    """_set_status_and_mirror injects clear_error on settled/refunded so a
    recovered row stops showing its last error; other statuses don't."""
    captured = {}

    async def fake_update(row_id, status, **fields):
        captured["status"] = status
        captured["fields"] = fields
        return True

    monkeypatch.setattr(driver, "_update_with_retry", fake_update)
    row = {"id": "exs_x", "kind": "order_refund"}
    assert await driver._set_status_and_mirror(None, row, "settled") is True
    assert captured["fields"].get("clear_error") is True

    captured.clear()
    assert await driver._set_status_and_mirror(None, row, "refunded", refund_tx_hash="0x" + "cc" * 32) is True
    assert captured["fields"].get("clear_error") is True

    captured.clear()
    assert await driver._set_status_and_mirror(None, row, "settling") is True
    assert "clear_error" not in captured["fields"]

    # An explicit error on a terminal write wins — no silent clear.
    captured.clear()
    assert await driver._set_status_and_mirror(None, row, "settled", error="late leg failed") is True
    assert "clear_error" not in captured["fields"]
    assert captured["fields"]["error"] == "late leg failed"


# --- 2. list truncation marker ------------------------------------------------


def _fake_row(i: int) -> dict:
    return {
        "id": f"exs_{i}",
        "kind": "trade",
        "ref_id": i,
        "status": "locked",
        "amount_ait": "1",
        "buyer_address": BUYER,
        "lock_tx_hash": LOCK_HASH,
        "error": None,
    }


@pytest.mark.asyncio
async def test_list_marks_truncation_instead_of_silent_500(capsys):
    rows_501 = [_fake_row(i) for i in range(501)]

    class _Db:
        _EXCHANGE_SETTLEMENT_OPEN_STATUSES = ("locked",)

        @staticmethod
        def list_exchange_settlements(status=None, limit=50):
            assert limit == 501, "the probe must ask for one past the display cap"
            return rows_501

    args = SimpleNamespace(status=["locked"])
    rc = await admin._cmd_list(_Db(), args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "500 row(s)" in out
    assert "TRUNCATED" in out


@pytest.mark.asyncio
async def test_list_no_marker_under_cap(capsys):
    class _Db:
        _EXCHANGE_SETTLEMENT_OPEN_STATUSES = ("locked",)

        @staticmethod
        def list_exchange_settlements(status=None, limit=50):
            return [_fake_row(1)]

    args = SimpleNamespace(status=["locked"])
    await admin._cmd_list(_Db(), args)
    out = capsys.readouterr().out
    assert "TRUNCATED" not in out


# --- 3. case/prefix-insensitive lock hash selector ----------------------------


def test_find_by_lock_hash_case_and_prefix_insensitive(ledger):
    sid = _insert()
    # Stored lowercase with 0x; operator pastes uppercased, bare, and 0X forms.
    for ref in (LOCK_HASH.upper(), LOCK_HASH[2:], "0X" + LOCK_HASH[2:].upper()):
        hits = bridge_db.find_exchange_settlements(ref)
        assert [r["id"] for r in hits] == [sid], f"ref {ref!r} missed the row"
    # The id selector still matches exactly.
    assert bridge_db.find_exchange_settlements(sid)[0]["id"] == sid


# --- 4. read verbs must not run init_db DDL -----------------------------------


def test_read_verbs_skip_init_db(tmp_path, monkeypatch):
    """list/inspect are read-only: init_db (DDL as root on the live ledger)
    runs only for the mutating verbs."""
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setattr(bridge_db, "DB_PATH", db_path)
    bridge_db.init_db()  # real schema; the spy below replaces init_db afterwards

    calls = []
    monkeypatch.setattr(bridge_db, "init_db", lambda: calls.append("init_db"))
    monkeypatch.setattr(admin.os, "geteuid", lambda: 0)
    monkeypatch.setenv("BLOCKCHAIN_MODE", "hub")

    assert admin.main(["--db", db_path, "list"]) == 0
    assert calls == [], "read-only 'list' ran init_db DDL"

    # A mutating verb still runs it (dry-run needs no row to reach the gate).
    assert admin.main(["--db", db_path, "write-off", "exs_missing", "--reason", "test"]) == 1
    assert calls == ["init_db"], "mutating verb skipped init_db"


# --- 5. dead thread fallback removed ------------------------------------------


def test_no_thread_fallback_in_exchange_monitor_source():
    src = open(exch_mon.__file__).read()
    start = src.index("def start_exchange_settlement_monitoring")
    body = src[start : src.index("\ndef ", start + 10)]
    assert "threading.Thread" not in body
    assert "run_in_executor" not in body


def test_start_without_loop_returns_none_and_logs(monkeypatch, caplog):
    """Sync context (no running loop): refuse loudly, spawn nothing —
    the module asyncio locks are loop-bound and a second loop would split
    their exclusion."""
    monkeypatch.setattr(exch_mon, "exchange_config_status", lambda: (True, ""))
    monkeypatch.setattr(exch_mon, "_exchange_config", lambda: None)
    import logging

    with caplog.at_level(logging.ERROR):
        task = exch_mon.start_exchange_settlement_monitoring()
    assert task is None
    assert any("No running event loop" in r.getMessage() for r in caplog.records)


# --- 6. empty expected_statuses is an error, not a disabled CAS ---------------


def test_empty_expected_statuses_raises(ledger):
    sid = _insert()
    with pytest.raises(ValueError, match="non-empty"):
        bridge_db.update_exchange_settlement(sid, "settling", expected_statuses=set())
    with pytest.raises(ValueError, match="non-empty"):
        bridge_db.update_exchange_settlement(sid, "settling", expected_statuses=[])
    # None still means "no CAS" — the monitor's unconditional writes rely on it.
    assert bridge_db.update_exchange_settlement(sid, "settling") is True
