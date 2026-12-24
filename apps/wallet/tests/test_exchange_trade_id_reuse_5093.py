"""#5093 pins — a reused trade number must never meet its predecessor silently.

AUDIT-WAL-EXCHANGE-TRADE-ID-REUSED-1: when exchange.db is older than the
wallet's bridge ledger, the exchange hands out trade numbers the wallet
has already settled. `_ensure_trade_rows` skipped a trade as soon as ANY
settlement row with that number existed — never comparing the lock hash,
the orders or the amount. The new trade stays `locked` forever, the
seller gets no ETH, the buyer gets no AIT, and nothing is logged.

Done-when: a new trade that meets an older settlement row with a
different lock raises an alert or gets its own row — it does not stay
locked silently. The (kind, ref_id) UNIQUE constraint makes a second row
structurally impossible, so the resolution is the alert: a monitor mark
plus the critical log line, fired once per colliding trade.

Harness: real exchange.db/bridge schemas, real `_ensure_trade_rows`.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import wallet_app.bridge.exchange_settlement_driver as esd
from wallet_app.bridge.bridge_db import (
    get_exchange_settlement,
    init_db,
    insert_exchange_settlement,
    monitor_mark,
)

SELLER_AIT = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
BUYER_AIT = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC"
SELLER_ETH = "0x90F79bf6EB2c4f870365E785982E1f101E93b906"
LOCK_OLD = "0x" + "ab" * 32
LOCK_NEW = "0x" + "cd" * 32


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge_db_path = tmp_path / "bridge.db"
    exchange_db_path = tmp_path / "exchange.db"
    monkeypatch.setenv("EXCHANGE_DATABASE_URL", f"sqlite:///{exchange_db_path}")
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(bridge_db_path)):
        init_db()
        from apps.exchange.simple_exchange import db as exchange_db_mod

        exchange_db_mod.init_db()
        yield {
            "bridge_db": str(bridge_db_path),
            "exchange_db": str(exchange_db_path),
            "cfg": SimpleNamespace(exchange_db_path=str(exchange_db_path)),
        }


def _exdb(env) -> sqlite3.Connection:
    conn = sqlite3.connect(env["exchange_db"])
    conn.row_factory = sqlite3.Row
    return conn


def _insert_order(env, *, backing_tx_hash: str | None, seller_eth: str | None = SELLER_ETH) -> int:
    conn = _exdb(env)
    cur = conn.execute(
        "INSERT INTO orders (order_type, amount, price, total, remaining, status, user_address,"
        " amount_ticks, price_ticks, filled_ticks, remaining_ticks, funded_state, expiry_height,"
        " backing_tx_hash, locked_ticks, seller_eth_address, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "SELL",
            "10",
            "0.001",
            "0.01",
            "10",
            "open",
            SELLER_AIT,
            1_000_000_000,
            10_000,
            0,
            1_000_000_000,
            "funded",
            None,
            backing_tx_hash,
            100_000_000_00,
            seller_eth,
            datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    conn.commit()
    oid = cur.lastrowid
    conn.close()
    assert oid is not None
    return int(oid)


def _insert_trade(env, *, sell_order_id: int, buy_order_id: int, amount: str = "39.95", total: str = "0.04") -> int:
    conn = _exdb(env)
    cur = conn.execute(
        "INSERT INTO trades (amount, price, total, buyer_address, seller_address, fee_ait,"
        " buy_order_id, sell_order_id, settlement_state)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (amount, "0.001", total, BUYER_AIT, SELLER_AIT, "0.05", buy_order_id, sell_order_id, "locked"),
    )
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    assert tid is not None
    return int(tid)


def _insert_buy_order(env) -> int:
    conn = _exdb(env)
    cur = conn.execute(
        "INSERT INTO orders (order_type, amount, price, total, remaining, status, user_address,"
        " amount_ticks, price_ticks, filled_ticks, remaining_ticks, funded_state, expiry_height,"
        " backing_tx_hash, locked_ticks, seller_eth_address, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BUY",
            "10",
            "0.001",
            "0.01",
            "10",
            "open",
            BUYER_AIT,
            1_000_000_000,
            10_000,
            0,
            1_000_000_000,
            "funded",
            None,
            None,
            0,
            None,
            datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    conn.commit()
    oid = cur.lastrowid
    conn.close()
    assert oid is not None
    return int(oid)


def _preexisting_settled_row(env, *, lock_tx_hash: str | None, amount_ait: str = "39.95", eth_amount: str = "0.04") -> None:
    """The wallet ledger's memory of the OLD trade number 1 — settled before
    the rollback, with the old lock hash."""
    with patch("wallet_app.bridge.bridge_db.DB_PATH", env["bridge_db"]):
        row_id = insert_exchange_settlement(
            "trade",
            1,
            buy_order_id=1,
            sell_order_id=1,
            buyer_address=BUYER_AIT,
            seller_address=SELLER_AIT,
            seller_eth_address=SELLER_ETH,
            amount_ait=Decimal(amount_ait),
            eth_amount=Decimal(eth_amount),
            fee_ait=Decimal("0.05"),
            lock_tx_hash=lock_tx_hash,
            status="settled",
        )
        assert row_id is not None


def _new_trade_number_one(env, *, lock_tx_hash: str | None) -> None:
    """The rolled-back exchange.db handing out trade number 1 again: a new
    sell order (its own backing lock) and a new trade with id 1."""
    buy_id = _insert_buy_order(env)
    sell_id = _insert_order(env, backing_tx_hash=lock_tx_hash)
    tid = _insert_trade(env, sell_order_id=sell_id, buy_order_id=buy_id)
    assert tid == 1, "the repro needs the autoincrement to hand out 1 again — first rows in a fresh db"


def _run(env) -> None:
    with patch("wallet_app.bridge.bridge_db.DB_PATH", env["bridge_db"]):
        esd._ensure_trade_rows(env["cfg"])


def _mark(env, key: str):
    with patch("wallet_app.bridge.bridge_db.DB_PATH", env["bridge_db"]):
        return monitor_mark(key)


# ---------------------------------------------------------------------------
# Attack pins — the audit's repro
# ---------------------------------------------------------------------------


def test_reused_trade_id_with_different_lock_alerts(env, caplog):
    """ATTACK — the audit's table row: exchange.db put back, trade number 1
    handed out again, the old settlement row settled under the OLD lock.
    The pass must raise the alert (monitor mark + critical log), not skip
    silently."""
    _preexisting_settled_row(env, lock_tx_hash=LOCK_OLD)
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)

    import logging

    with caplog.at_level(logging.CRITICAL):
        _run(env)

    marks = [m for m in caplog.messages if "ALERT" in m]
    assert marks, "a reused trade number meeting a different lock must raise the alert — not stay locked silently"
    assert _mark(env, "trade-id-mismatch:1") is not None, "the alert must be durable — a monitor mark, not only a log line"


def test_mismatch_alerts_once_not_every_poll(env, caplog):
    """The alert fires once per colliding trade — the scan keeps skipping
    afterwards (the collision awaits operator reconciliation, the row cannot
    be created under the UNIQUE key), but it must not spam every poll."""
    _preexisting_settled_row(env, lock_tx_hash=LOCK_OLD)
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)

    import logging

    with caplog.at_level(logging.CRITICAL):
        _run(env)
    first = len([m for m in caplog.messages if "ALERT" in m])
    assert first >= 1
    caplog.clear()
    with caplog.at_level(logging.CRITICAL):
        _run(env)
    second = len([m for m in caplog.messages if "ALERT" in m])
    assert second == 0, "the alert must not repeat every poll once the mark exists"


def test_legacy_null_lock_mismatch_on_amounts_alerts(env, caplog):
    """The strong lock comparison is impossible when the old row predates
    the lock column — the fallback identity fields (amounts, addresses)
    decide: a collision that differs there is still a collision."""
    _preexisting_settled_row(env, lock_tx_hash=None, amount_ait="11.0", eth_amount="0.011")
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)  # amounts 39.95/0.04 — different

    import logging

    with caplog.at_level(logging.CRITICAL):
        _run(env)
    assert any("ALERT" in m for m in caplog.messages), (
        "a legacy row meeting a trade with different amounts is the same reuse — it must not skip silently"
    )


# ---------------------------------------------------------------------------
# Controls — the same trade must keep skipping silently
# ---------------------------------------------------------------------------


def test_matching_settlement_row_skips_silently(env, caplog):
    """CONTROL — the normal replay case: the settlement row IS this trade
    (same lock, same amounts, same addresses). No alert, no mark, no noise."""
    _preexisting_settled_row(env, lock_tx_hash=LOCK_NEW)
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)

    import logging

    with caplog.at_level(logging.CRITICAL):
        _run(env)
    assert not any("ALERT" in m for m in caplog.messages)
    assert _mark(env, "trade-id-mismatch:1") is None


def test_matching_legacy_row_skips_silently(env, caplog):
    """CONTROL — a legacy null-lock row whose amounts/addresses DO match is
    indistinguishable from the trade itself — no false alarm."""
    _preexisting_settled_row(env, lock_tx_hash=None)  # same amounts as the new trade
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)

    import logging

    with caplog.at_level(logging.CRITICAL):
        _run(env)
    assert not any("ALERT" in m for m in caplog.messages)


def test_no_collision_creates_the_row_as_before(env):
    """CONTROL — a fresh trade with no existing settlement row gets its row
    exactly as before the fix."""
    _new_trade_number_one(env, lock_tx_hash=LOCK_NEW)
    _run(env)
    with patch("wallet_app.bridge.bridge_db.DB_PATH", env["bridge_db"]):
        row = get_exchange_settlement("trade", 1)
    assert row is not None
    assert row["lock_tx_hash"] == LOCK_NEW
