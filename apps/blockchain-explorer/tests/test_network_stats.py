"""Tests for GET /api/analytics/network-stats semantics.

total_ait must be circulating supply (account balances converted from base
units), transfer_volume_ait the labeled cumulative volume, and anchored_offers
the distinct offer anchors across GPU_MARKET/GPU_MARKETPLACE/GPU_REGISTER —
the same keys the marketplace page uses for confirmation. A failed read
answers 503, never zeros.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from pathlib import Path

import pytest
from fastapi import HTTPException

import chain_client
from routers import analytics

# Rows are scoped to the configured chain (#1620); resolve it the same way
# the app does so the fixture follows CHAIN_ID/AITBC_CHAIN_ID overrides.
_CHAIN = chain_client.default_chain_id()
_FOREIGN = "ait-otherchain"


@pytest.fixture(name="chain_db")
def chain_db_fixture(tmp_path: Path, monkeypatch) -> Path:
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE account (chain_id VARCHAR NOT NULL, address VARCHAR NOT NULL, balance BIGINT NOT NULL, nonce BIGINT NOT NULL, updated_at DATETIME NOT NULL, PRIMARY KEY (chain_id, address))"
    )
    conn.execute(
        'CREATE TABLE "transaction" (id INTEGER PRIMARY KEY, chain_id VARCHAR, tx_hash VARCHAR, block_height INTEGER, sender VARCHAR, recipient VARCHAR, payload JSON, created_at DATETIME, nonce BIGINT, value BIGINT, fee BIGINT, type VARCHAR, status VARCHAR, timestamp VARCHAR, tx_metadata VARCHAR)'
    )
    conn.executemany(
        "INSERT INTO account (chain_id, address, balance, nonce, updated_at) VALUES (?, ?, ?, 0, '2026-01-01')",
        # 1 AIT + 2 AIT in base units (36e6 per AIT); a foreign-chain row
        # proves the reads are chain-scoped (#1620).
        [(_CHAIN, "0xaaa", 36_000_000), (_CHAIN, "0xbbb", 72_000_000), (_FOREIGN, "0xccc", 360_000_000)],
    )
    conn.executemany(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, ?, 1, '0xs', '0xr', ?, ?, ?, 'confirmed')",
        [
            (_CHAIN, "0xt1", '{"offer_id": "sw_1"}', 0, "GPU_MARKET"),
            (_CHAIN, "0xt2", '{"offer_id": "sw_2"}', 0, "GPU_MARKET"),
            (_CHAIN, "0xt3", '{"gpu_id": "gpu-1"}', 0, "GPU_REGISTER"),
            (_CHAIN, "0xt4", '{"gpu_id": "gpu-1"}', 0, "GPU_REGISTER"),  # re-register: counts once
            (_CHAIN, "0xt5", "{}", 36_000_000, "TRANSFER"),  # 1 AIT volume
            # Foreign-chain rows that must not leak into any aggregate.
            (_FOREIGN, "0xt9", '{"offer_id": "sw_foreign"}', 0, "GPU_MARKET"),
            (_FOREIGN, "0xt10", "{}", 360_000_000, "TRANSFER"),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(analytics, "chain_db_path", lambda: db)
    return db


def test_network_stats_supply_and_anchors(chain_db):
    stats = asyncio.run(analytics.api_network_stats())
    assert stats["total_ait"] == 3.0  # 108e6 units / 36e6
    assert stats["transfer_volume_ait"] == 1.0  # 36e6 units / 36e6
    # new name and deprecated alias carry the same value
    assert stats["anchored_offers"] == 3  # sw_1, sw_2, gpu-1 (distinct)
    assert stats["active_offers"] == stats["anchored_offers"]
    assert stats["total_transactions"] == 5
    assert stats["unique_nodes"] == 1  # one sender
    assert stats["unique_providers"] == 0  # no provider fields in payloads


def test_network_stats_no_db_path_is_503(monkeypatch):
    monkeypatch.setattr(analytics, "chain_db_path", lambda: None)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(analytics.api_network_stats())
    assert excinfo.value.status_code == 503


def test_network_stats_db_without_table_is_503(tmp_path, monkeypatch):
    db = tmp_path / "chain.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE account (chain_id VARCHAR, balance BIGINT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(analytics, "chain_db_path", lambda: db)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(analytics.api_network_stats())
    assert excinfo.value.status_code == 503


def test_network_stats_unreadable_db_is_503(tmp_path, monkeypatch):
    db = tmp_path / "chain.db"
    db.write_bytes(b"not a sqlite database")
    monkeypatch.setattr(analytics, "chain_db_path", lambda: db)

    opened = []
    closed = []
    real_connect = chain_client.aiosqlite.connect

    def connect_spy(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        real_close = conn.close

        async def tracked_close():
            await real_close()
            closed.append(conn)

        conn.close = tracked_close
        opened.append(conn)
        return conn

    monkeypatch.setattr(chain_client.aiosqlite, "connect", connect_spy)

    async def run():
        try:
            with pytest.raises(HTTPException) as excinfo:
                await analytics.api_network_stats()
            assert excinfo.value.status_code == 503
            assert len(opened) == 2
            assert closed == opened
        finally:
            for conn in opened:
                if conn not in closed:
                    with suppress(Exception):
                        await conn.close()

    asyncio.run(run())


def test_network_stats_db_path_oserror_is_503(monkeypatch):
    def _raise(*_args, **_kwargs):
        raise PermissionError("[REDACTED simulated permission denied]")

    monkeypatch.setattr(analytics, "chain_db_path", _raise)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(analytics.api_network_stats())
    assert excinfo.value.status_code == 503
    assert "permission" not in excinfo.value.detail.lower()


def test_network_stats_provider_fields(chain_db):
    conn = sqlite3.connect(chain_db)
    conn.execute(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, '0xt6', 1, '0xs', '0xr', '{\"offer_id\":\"sw_3\",\"provider_address\":\"0xprov\"}', 0, 'GPU_MARKET', 'confirmed')",
        (_CHAIN,),
    )
    conn.commit()
    conn.close()

    stats = asyncio.run(analytics.api_network_stats())
    assert stats["unique_providers"] == 1
    assert stats["active_offers"] == 4


def test_top_addresses_volume_in_ait(chain_db):
    result = asyncio.run(analytics.api_top_addresses())
    assert len(result["addresses"]) == 1
    # 36e6 base units -> 1.0 AIT
    assert result["addresses"][0]["volume"] == 1.0


def test_network_stats_excludes_rejected_and_unsealed_rows(chain_db):
    """#2496: apply-rejected rows (status='rejected', block_height NULL) are
    not chain activity — no aggregate may count them as transactions,
    senders, providers, offers or volume."""
    conn = sqlite3.connect(chain_db)
    conn.executemany(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, ?, NULL, ?, '0xr', ?, ?, ?, ?)",
        [
            # Apply-rejected: never sealed — the #2496 defect class.
            (_CHAIN, "0xrej1", "0xs", '{"offer_id": "rej_offer"}', 360_000_000, "GPU_MARKET", "rejected"),
            (_CHAIN, "0xrej2", "0xghost", "{}", 360_000_000, "TRANSFER", "rejected"),
            # Pending writeback (NULL height, non-confirmed status).
            (_CHAIN, "0xpend1", "0xghost2", "{}", 36_000_000, "TRANSFER", "pending"),
        ],
    )
    conn.commit()
    conn.close()

    stats = asyncio.run(analytics.api_network_stats())
    # Baseline from the fixture: 5 confirmed chain txs, 1 AIT transfer volume,
    # 3 anchored offers, 1 unique sender, 0 providers.
    assert stats["total_transactions"] == 5
    assert stats["unique_nodes"] == 1
    assert stats["unique_providers"] == 0
    assert stats["anchored_offers"] == 3
    assert stats["transfer_volume_ait"] == 1.0

    result = asyncio.run(analytics.api_top_addresses())
    assert len(result["addresses"]) == 1
    assert result["addresses"][0]["volume"] == 1.0


def test_top_addresses_is_cached_within_ttl(chain_db):
    """#3122: repeated identical analytics reads must not rescan the table."""
    first = asyncio.run(analytics.api_top_addresses())
    conn = sqlite3.connect(chain_db)
    conn.execute(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, '0xnew1', 1, '0xnew', '0xr', '{}', 0, 'TRANSFER', 'confirmed')",
        (_CHAIN,),
    )
    conn.commit()
    conn.close()
    second = asyncio.run(analytics.api_top_addresses())
    assert second == first  # cached payload, not a fresh scan


def test_top_addresses_cache_expires(chain_db, monkeypatch):
    """After the TTL the endpoint rescans — new rows become visible."""
    first = asyncio.run(analytics.api_top_addresses())
    assert len(first["addresses"]) == 1

    # Force every cached entry to be expired.
    monkeypatch.setattr(analytics, "_ANALYTICS_TTL_SECONDS", -1.0)

    conn = sqlite3.connect(chain_db)
    conn.execute(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, '0xnew3', 1, '0xnew2', '0xr', '{}', 0, 'TRANSFER', 'confirmed')",
        (_CHAIN,),
    )
    conn.commit()
    conn.close()
    second = asyncio.run(analytics.api_top_addresses())
    # the rescan sees the new sender; the cached answer would not
    assert any(a["address"] == "0xnew2" for a in second["addresses"])


def test_network_stats_is_cached_within_ttl(chain_db):
    first = asyncio.run(analytics.api_network_stats())
    conn = sqlite3.connect(chain_db)
    conn.execute(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, '0xnew2', 1, '0xnew', '0xr', '{}', 0, 'TRANSFER', 'confirmed')",
        (_CHAIN,),
    )
    conn.commit()
    conn.close()
    second = asyncio.run(analytics.api_network_stats())
    assert second == first
    assert second["total_transactions"] == 5  # stale count proves the cache served it


def test_top_addresses_limits_share_one_scan(chain_db, monkeypatch):
    conn = sqlite3.connect(chain_db)
    conn.execute(
        "INSERT INTO \"transaction\" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status) VALUES (?, '0xcachepin', 1, '0xalpha', '0xr', '{}', 0, 'TRANSFER', 'confirmed')",
        (_CHAIN,),
    )
    conn.commit()
    conn.close()

    opens = []
    base_connect = analytics.chain_db_connect

    def counting_connect(path):
        opens.append(path)
        return base_connect(path)

    monkeypatch.setattr(analytics, "chain_db_connect", counting_connect)

    async def read_limits():
        rows = []
        for limit in [1, 3, 2, 1]:
            body = await analytics.api_top_addresses(limit=limit)
            rows.append([entry["address"] for entry in body["addresses"]])
        return rows

    single, full, pair, single_again = asyncio.run(read_limits())
    assert [len(single), len(full), len(pair), len(single_again)] == [1, 2, 2, 1]
    assert single == full[:1]
    assert full == ["0xs", "0xalpha"]
    assert pair == full
    assert single_again == single
    assert opens == [chain_db]


def test_top_addresses_cache_evicts_least_recently_used_chain(chain_db, monkeypatch):
    opens = []
    base_connect = analytics.chain_db_connect

    def counting_connect(path):
        opens.append(path)
        return base_connect(path)

    monkeypatch.setattr(analytics, "chain_db_connect", counting_connect)
    monkeypatch.setattr(analytics, "_TOP_ADDRESSES_CACHE_MAX", 2)
    monkeypatch.setattr(analytics, "_top_addresses_cache", type(analytics._top_addresses_cache)())

    async def read_chains():
        counts = []
        for chain_id in (_CHAIN, _FOREIGN, _CHAIN, "ait-missing", _CHAIN, _FOREIGN):
            await analytics.api_top_addresses(chain_id=chain_id, limit=1)
            counts.append(len(opens))
        return counts

    assert asyncio.run(read_chains()) == [1, 2, 2, 3, 3, 4]
    assert set(opens) == {chain_db}
