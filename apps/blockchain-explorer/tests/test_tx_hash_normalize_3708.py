"""#3708: GET /api/transactions/{tx_hash} must find a transaction however the
caller spells the hash — bare, uppercase, or canonical 0x-lowercase — like
/api/transactions/by-hash/ already does.
"""

from __future__ import annotations

import asyncio
import sqlite3

import chain_client
from chain_db_fixture import create_chain_db, insert_blocks, patch_chain_db

CANONICAL = "0x" + "ab" * 32
BARE = "ab" * 32


def _seed(monkeypatch, tmp_path, stored_hash: str) -> None:
    db = create_chain_db(tmp_path)
    insert_blocks(db, 1, with_txs=True)
    conn = sqlite3.connect(db)
    conn.execute('UPDATE "transaction" SET tx_hash = ?', (stored_hash,))
    conn.commit()
    conn.close()
    patch_chain_db(monkeypatch, db)


def test_bare_hash_finds_canonical_row(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path, CANONICAL)
    out = asyncio.run(chain_client.get_transaction(BARE))
    assert out["hash"] == CANONICAL


def test_uppercase_hash_finds_canonical_row(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path, CANONICAL)
    out = asyncio.run(chain_client.get_transaction("0x" + BARE.upper()))
    assert out["hash"] == CANONICAL


def test_uppercase_bare_hash_finds_canonical_row(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path, CANONICAL)
    out = asyncio.run(chain_client.get_transaction(BARE.upper()))
    assert out["hash"] == CANONICAL


def test_legacy_noncanonical_row_still_found(monkeypatch, tmp_path):
    """A row stored without canonical spelling is caught by the legacy scan."""
    _seed(monkeypatch, tmp_path, BARE.upper())
    out = asyncio.run(chain_client.get_transaction(CANONICAL))
    assert out["hash"] == BARE.upper()


def test_unknown_hash_returns_empty(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path, CANONICAL)
    out = asyncio.run(chain_client.get_transaction("0x" + "cd" * 32))
    assert out == {}
