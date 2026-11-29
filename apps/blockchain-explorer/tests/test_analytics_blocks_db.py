"""Analytics + blocks DB-heavy paths and overview RPC fallback."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from chain_db_fixture import create_chain_db, insert_blocks, patch_chain_db
from main import app
from routers import analytics
import routers.analytics as analytics_router
import routers.blocks as blocks_router


@pytest.fixture
def client():
    return TestClient(app)


def test_activity_timeline_unknown_type_gets_hsl_color(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    patch_chain_db(monkeypatch, db)
    now = datetime.now(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db)
    conn.execute(
        'INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (
            "0xcustom",
            "0xs",
            "0xr",
            "{}",
            1,
            now,
            "CUSTOM_TEST_TYPE",
            "confirmed",
            0,
            0,
            0,
        ),
    )
    conn.commit()
    conn.close()

    out = asyncio.run(analytics.api_activity_timeline(days=7))
    assert out["labels"]
    dataset = out["datasets"][0]
    assert dataset["label"] == "CUSTOM_TEST_TYPE"
    assert dataset["backgroundColor"].startswith("hsl(")


def test_activity_timeline_excludes_unsealed_rows(monkeypatch, tmp_path):
    """#2496: apply-rejected rows (status='rejected', block_height NULL) are
    not chain activity — the timeline counts sealed rows only. This replaces
    the #2409 SOME_FUTURE_TYPE name workaround, which the status filter made
    unnecessary."""
    db = create_chain_db(tmp_path)
    patch_chain_db(monkeypatch, db)
    now = datetime.now(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db)
    rows = [
        # (tx_hash, sender, recipient, payload, block_height, created_at, type, status, value, fee, nonce)
        ("0xok", "0xs", "0xr", "{}", 1, now, "TRANSFER", "confirmed", 36_000_000, 0, 0),
        ("0xrej", "0xs", "0xr", "{}", None, now, "TRANSFER", "rejected", 36_000_000, 0, 1),
        ("0xpend", "0xghost", "0xr", "{}", None, now, "GPU_MARKET", "pending", 0, 0, 0),
        # A confirmed row with NULL height is a pending writeback, not a seal.
        ("0xnoh", "0xghost2", "0xr", "{}", None, now, "GPU_MARKET", "confirmed", 0, 0, 0),
    ]
    for row in rows:
        conn.execute('INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)', row)
    conn.commit()
    conn.close()

    out = asyncio.run(analytics.api_activity_timeline(days=7))
    counts = {d["label"]: sum(d["data"]) for d in out["datasets"]}
    assert counts == {"TRANSFER": 1}

    top = asyncio.run(analytics.api_top_addresses())
    assert len(top["addresses"]) == 1
    assert top["addresses"][0]["transaction_count"] == 1
    assert top["addresses"][0]["volume"] == 1.0

    rep = asyncio.run(analytics.api_provider_reputation("0xghost"))
    assert rep["transactions"] == 0
    rep_ok = asyncio.run(analytics.api_provider_reputation("0xs"))
    assert rep_ok["transactions"] == 1


def test_provider_reputation_score_levels(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    patch_chain_db(monkeypatch, db)
    conn = sqlite3.connect(db)
    first = (datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(5):
        conn.execute(
            'INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (f"0x{i:064x}", "0xprov", "0xr", "{}", 1, first, "GPU_MARKET", "confirmed", 36_000_000, 0, i),
        )
    conn.commit()
    conn.close()

    out = asyncio.run(analytics.api_provider_reputation("0xprov"))
    assert out["transactions"] == 5
    assert out["gpu_offers"] == 5
    assert out["level"] in ("Established", "Trusted", "Elite")
    assert out["total_volume"] >= 1.0


@pytest.mark.parametrize(("tx_type", "count"), [("TRANSFER", 14), ("GPU_MARKET", 5)])
def test_inbound_unsolicited_activity_does_not_build_provider_reputation(monkeypatch, tmp_path, tx_type, count):
    db = create_chain_db(tmp_path)
    patch_chain_db(monkeypatch, db)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            'INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            [
                (f"0x{i:064x}", f"0xstranger{i}", "0xprov", "{}", 1, "2026-01-01", tx_type, "confirmed", 1, 0, i)
                for i in range(count)
            ],
        )
    out = asyncio.run(analytics.api_provider_reputation("0xprov"))
    assert (out["level"], out["transactions"], out["gpu_offers"], out["days_active"]) == ("New", 0, 0, 0)


def test_reputation_includes_provider_offer_and_only_sealed_positive_release(monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    patch_chain_db(monkeypatch, db)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            'INSERT INTO "transaction" VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            [
                ("0xoffer", "0xprov", "0xrouter", "{}", 1, "2026-01-01", "GPU_MARKET", "confirmed", 0, 0, 0),
                ("0xpaid", "0xsettler", "0xprov", "{}", 2, "2026-01-01", "ESCROW_RELEASE", "confirmed", 36_000_000, 0, 1),
                ("0xpending", "0xsettler", "0xprov", "{}", None, "2026-01-01", "ESCROW_RELEASE", "pending", 36_000_000, 0, 2),
                ("0xzero", "0xsettler", "0xprov", "{}", 2, "2026-01-01", "ESCROW_RELEASE", "confirmed", 0, 0, 3),
                ("0xrefund", "0xsettler", "0xprov", "{}", 2, "2026-01-01", "ESCROW_REFUND", "confirmed", 36_000_000, 0, 4),
            ],
        )
    out = asyncio.run(analytics.api_provider_reputation("0xprov"))
    assert (out["transactions"], out["gpu_offers"], out["total_volume"]) == (2, 1, 1.0)


def test_analytics_overview_rpc_404_via_client(client, monkeypatch):
    """501 intent when RPC has no overview now passes through unwrapped."""
    monkeypatch.setattr(analytics_router, "USE_DATA_LAYER", False)

    class FakeResponse:
        status_code = 404
        text = "n/a"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def get(self, url, params=None):
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: FakeClient())
    resp = client.get("/api/analytics/overview")
    assert resp.status_code == 501


def test_block_by_height_includes_transactions(client, monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    insert_blocks(db, 1, with_txs=True)
    patch_chain_db(monkeypatch, db)
    resp = client.get("/api/blocks/1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["height"] == 1
    assert len(body["transactions"]) == 1


def test_non_empty_blocks_include_nested_tx_rows(client, monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    insert_blocks(db, 2, with_txs=True)
    patch_chain_db(monkeypatch, db)
    resp = client.get("/api/blocks/non-empty", params={"limit": 5})
    assert resp.status_code == 200
    blocks = resp.json()["blocks"]
    assert len(blocks) == 2
    assert blocks[0]["transactions"][0]["tx_hash"]


def test_blocks_by_address_like_escape(client, monkeypatch, tmp_path):
    db = create_chain_db(tmp_path)
    insert_blocks(db, 1, with_txs=True)
    conn = sqlite3.connect(db)
    conn.execute('UPDATE "transaction" SET sender = ?', ("0xweird_addr",))
    conn.commit()
    conn.close()
    patch_chain_db(monkeypatch, db)

    address = "0xweird_addr"
    resp = client.get(f"/api/blocks/by-address/{quote(address, safe='')}")
    assert resp.status_code == 200
    assert len(resp.json()["blocks"]) == 1


def test_block_by_height_reuses_embedded_transactions(monkeypatch):
    """api_block must not re-scan the transaction table: get_block already
    embeds the (capped) list — the endpoint's own query used to bypass that
    cap with a second unbounded per-block read."""

    async def fake_get_block(height, chain_id=None):
        return {"height": height, "hash": "0xh", "transactions": [{"tx_hash": "0xt"}]}

    monkeypatch.setattr(blocks_router, "get_block", fake_get_block)

    def _boom(*_a, **_k):
        raise AssertionError("api_block must not open a second DB connection")

    monkeypatch.setattr(blocks_router, "chain_db_connect", _boom)

    out = asyncio.run(blocks_router.api_block(1))
    assert out["transactions"] == [{"tx_hash": "0xt"}]


def test_block_by_height_rpc_path_gets_empty_transactions(monkeypatch):
    """The RPC fallback of get_block carries no transaction list — the
    endpoint still answers with an empty list rather than 500."""

    async def fake_get_block(height, chain_id=None):
        return {"height": height, "hash": "0xh"}

    monkeypatch.setattr(blocks_router, "get_block", fake_get_block)

    out = asyncio.run(blocks_router.api_block(1))
    assert out["transactions"] == []


def test_block_by_hash_rpc_scan_finds_match(monkeypatch):
    monkeypatch.setattr(blocks_router, "chain_db_path", lambda: None)
    target_hash = "0x" + "bb" * 32

    class FakeResponse:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def get(self, url, params=None):
            if url.endswith("/rpc/head"):
                return FakeResponse(200, {"height": 100, "hash": "0xother"})
            if url.endswith("/rpc/blocks-range"):
                return FakeResponse(200, {"blocks": [{"height": 99, "hash": target_hash, "tx_count": 0}]})
            return FakeResponse(404, {})

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: FakeClient())
    out = asyncio.run(blocks_router.api_block_by_hash(target_hash))
    assert out["hash"] == target_hash
