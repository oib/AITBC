"""#3710: /api/search/transactions, /api/search/blocks and
/api/analytics/overview proxied /rpc/search/* and /rpc/analytics/overview —
routes the chain node never served, so search answered 200-empty and
overview 500. The routes now read the local chain.db directly."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from chain_db_fixture import create_chain_db
import routers.analytics as analytics_router
import routers.search as search_router

_UNITS_PER_AIT = 36_000_000


def _patch_dbs(monkeypatch, db_file) -> None:
    # raising=False: the pre-#3710 search router never imported chain_db_path
    # (it proxied dead RPC routes), so the pin must still run — and fail on
    # the route's actual response — against unfixed code.
    monkeypatch.setattr(search_router, "chain_db_path", lambda: db_file, raising=False)
    monkeypatch.setattr(analytics_router, "chain_db_path", lambda: db_file)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _insert_tx(
    db_file, tx_hash, sender, recipient, value, tx_type="TRANSFER", status="confirmed", created_at=None, block_height=1
):
    conn = sqlite3.connect(db_file)
    conn.execute(
        'INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (
            tx_hash,
            sender,
            recipient,
            "{}",
            block_height,
            created_at or _ts(datetime.now(UTC)),
            tx_type,
            status,
            value,
            0,
            0,
        ),
    )
    conn.commit()
    conn.close()


def _insert_block(db_file, height, proposer, timestamp, tx_count=0):
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO block VALUES (?,?,?,?,?,?)",
        (height, f"0x{height:064x}", proposer, timestamp, tx_count, "0xroot"),
    )
    conn.commit()
    conn.close()


def test_search_transactions_returns_db_rows_newest_first(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC)
    _insert_tx(db, "0xaaa", "0xSenderA", "0xRecvA", 2 * _UNITS_PER_AIT, created_at=_ts(now - timedelta(minutes=5)))
    _insert_tx(db, "0xbbb", "0xSenderB", "0xRecvB", _UNITS_PER_AIT // 2, tx_type="GPU_MARKET", created_at=_ts(now))

    out = asyncio.run(search_router.search_transactions())
    hashes = [t["tx_hash"] for t in out["transactions"]]
    assert hashes == ["0xbbb", "0xaaa"]
    assert out["transactions"][0]["value"] == _UNITS_PER_AIT // 2


def test_search_transactions_filters_address_amount_type_and_window(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC)
    _insert_tx(db, "0xaaa", "0xSenderA", "0xRecvA", 2 * _UNITS_PER_AIT, created_at=_ts(now - timedelta(hours=2)))
    _insert_tx(db, "0xbbb", "0xSenderB", "0xRecvB", _UNITS_PER_AIT // 2, tx_type="GPU_MARKET", created_at=_ts(now))

    # address: partial LIKE on sender/recipient/tx_hash/payload, case-insensitive
    out = asyncio.run(search_router.search_transactions(address="sendera"))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xaaa"]

    # amount bounds are AIT; value is stored in compute-units
    out = asyncio.run(search_router.search_transactions(amount_min=Decimal("1")))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xaaa"]
    out = asyncio.run(search_router.search_transactions(amount_max=Decimal("1")))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xbbb"]

    # type match is case-insensitive
    out = asyncio.run(search_router.search_transactions(tx_type="gpu_market"))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xbbb"]

    # since/until window: since=now-1h keeps only the newer row, until=now-1h
    # keeps only the older one
    out = asyncio.run(search_router.search_transactions(since=_ts(now - timedelta(hours=1))))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xbbb"]
    out = asyncio.run(search_router.search_transactions(until=_ts(now - timedelta(hours=1))))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xaaa"]
    # a bare-date until extends to end of day
    out = asyncio.run(search_router.search_transactions(until=now.strftime("%Y-%m-%d")))
    assert {t["tx_hash"] for t in out["transactions"]} == {"0xaaa", "0xbbb"}


def test_search_transactions_paginates(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC)
    for i in range(3):
        _insert_tx(db, f"0xt{i}", "0xs", "0xr", 0, created_at=_ts(now - timedelta(minutes=i)))

    out = asyncio.run(search_router.search_transactions(limit=2, offset=0))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xt0", "0xt1"]
    out = asyncio.run(search_router.search_transactions(limit=2, offset=2))
    assert [t["tx_hash"] for t in out["transactions"]] == ["0xt2"]


def test_search_blocks_filters_validator_min_tx_and_window(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC)
    _insert_block(db, 1, "0xPropA", _ts(now - timedelta(hours=3)), tx_count=5)
    _insert_block(db, 2, "0xPropB", _ts(now), tx_count=0)
    _insert_block(db, 3, "0xpropa", _ts(now - timedelta(hours=1)), tx_count=9)

    out = asyncio.run(search_router.search_blocks())
    assert [b["height"] for b in out["blocks"]] == [3, 2, 1]
    assert out["blocks"][0]["txCount"] == 9

    out = asyncio.run(search_router.search_blocks(validator="0xpropA"))
    assert [b["height"] for b in out["blocks"]] == [3, 1]

    out = asyncio.run(search_router.search_blocks(min_tx=5))
    assert [b["height"] for b in out["blocks"]] == [3, 1]

    out = asyncio.run(search_router.search_blocks(since=_ts(now - timedelta(hours=2))))
    assert [b["height"] for b in out["blocks"]] == [3, 2]


def test_overview_aggregates_from_chain_db(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC).replace(tzinfo=None)
    # sealed rows only: the rejected/pending rows must not count (#2496 predicate)
    _insert_tx(db, "0xok1", "0xalice", "0xbob", _UNITS_PER_AIT, created_at=_ts(now - timedelta(hours=1)))
    _insert_tx(
        db, "0xok2", "0xbob", "0xcarol", 2 * _UNITS_PER_AIT, tx_type="GPU_MARKET", created_at=_ts(now - timedelta(minutes=30))
    )
    _insert_tx(
        db, "0xrej", "0xmallory", "0xbob", 99 * _UNITS_PER_AIT, status="rejected", block_height=None, created_at=_ts(now)
    )
    _insert_tx(db, "0xold", "0xancient", "0xbob", 99 * _UNITS_PER_AIT, created_at=_ts(now - timedelta(days=10)))
    # three blocks 60s apart inside the window -> avg_block_time 60.0s
    for i, h in enumerate((1, 2, 3)):
        _insert_block(db, h, "0xprop", _ts(now - timedelta(hours=2) + timedelta(seconds=60 * i)))

    out = asyncio.run(analytics_router.analytics_overview(period="24h"))
    assert out["total_transactions"] == "2"
    assert out["transaction_volume"] == "3.00 AITBC"
    assert out["active_addresses"] == "3"
    assert out["avg_block_time"] == "60.0s"
    assert len(out["volume_data"]["labels"]) == 24
    assert len(out["activity_data"]["values"]) == 24
    assert sum(out["activity_data"]["values"]) == 2
    assert sum(out["volume_data"]["values"]) == 3.0


def test_overview_period_buckets_and_invalid_period(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    _patch_dbs(monkeypatch, db)
    now = datetime.now(UTC).replace(tzinfo=None)
    _insert_tx(db, "0xok", "0xs", "0xr", _UNITS_PER_AIT, created_at=_ts(now))

    weekly = asyncio.run(analytics_router.analytics_overview(period="7d"))
    assert len(weekly["activity_data"]["labels"]) == 7
    assert sum(weekly["activity_data"]["values"]) == 1

    with pytest.raises(HTTPException) as exc:
        asyncio.run(analytics_router.analytics_overview(period="1y"))
    assert exc.value.status_code == 400


def test_search_and_overview_missing_db(monkeypatch):
    monkeypatch.setattr(search_router, "chain_db_path", lambda: None, raising=False)
    monkeypatch.setattr(analytics_router, "chain_db_path", lambda: None)

    out = asyncio.run(search_router.search_transactions())
    assert out == {"transactions": []}
    out = asyncio.run(search_router.search_blocks())
    assert out == {"blocks": []}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(analytics_router.analytics_overview())
    assert exc.value.status_code == 503
