"""#4962 — operator seed path for the mempool abort-requeue outbox.

S98-class dead-letter plays need a row in ``mempool_requeue_outbox`` but the
playbook forbids sqlite INSERT seeding and natural induction is unreliable on
a mesh. This file pins the deliberate induction contract:

- ``seed_requeue_outbox`` parks operator-supplied content durably and the row
  is admitted ONLY through the normal ``retry_requeue_outbox`` → ``add``
  path — seeding never bypasses admission;
- content resolution order is explicit ``content`` → pending mempool entry →
  sealed transaction envelope/payload, and an unresolvable ``tx_hash`` is a
  404, never a silent create;
- the RPC route is hard-gated: ``MEMPOOL_REQUEUE_SEED_ENABLED`` off answers
  403, ``confirm=false`` answers 400 — the live fleet never arms the flag.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

import aitbc_chain.mempool as mempool_module
from aitbc_chain.config import settings
from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.rpc.routers.mempool_requeue import SeedRequeueOutboxRequest, seed_requeue_outbox_route

CHAIN = "seed-test"


def _tx(tx_hash: str, fee: int = 1) -> dict:
    return {
        "tx_hash": tx_hash,
        "from": "0x" + "aa" * 20,
        "to": "0x" + "bb" * 20,
        "type": "TRANSFER",
        "amount": 1,
        "fee": fee,
        "nonce": 0,
    }


def _pool(tmp_path: Path) -> tuple[DatabaseMempool, Path]:
    db_path = tmp_path / "mempool.db"
    return DatabaseMempool(f"sqlite:///{db_path}", max_size=100, min_fee=0), db_path


def _outbox_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT tx_hash, attempts, last_error FROM mempool_requeue_outbox ORDER BY tx_hash").fetchall()
    finally:
        conn.close()


def _dead_letter_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT tx_hash FROM mempool_requeue_dead_letter").fetchall()
    finally:
        conn.close()


def test_seed_parks_row_then_normal_admission(tmp_path):
    """A seeded row sits in the outbox and readmits through the real add()
    path on the next selection — seeding itself admits nothing."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "11" * 32

    result = pool.seed_requeue_outbox(CHAIN, tx_hash, _tx(tx_hash), error="drill")
    assert result["seeded"] is True
    assert result["attempts"] == 0
    assert _outbox_rows(db_path) == [(tx_hash, 0, "drill")]
    assert pool.list_transactions(CHAIN) == []  # parked, not admitted

    assert pool.retry_requeue_outbox(CHAIN) == 1
    assert {t.tx_hash for t in pool.list_transactions(CHAIN)} == {tx_hash}
    assert _outbox_rows(db_path) == []


def test_seed_rejects_non_dict_content(tmp_path):
    pool, _ = _pool(tmp_path)
    with pytest.raises(ValueError, match="tx object"):
        pool.seed_requeue_outbox(CHAIN, "0x" + "22" * 32, ["not", "a", "dict"])  # type: ignore[arg-type]


def test_seeded_row_exhausts_into_dead_letter(tmp_path):
    """A seeded row whose content fails admission archives exactly like a
    naturally parked one — the DLQ drill needs no special casing."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "33" * 32
    bad = _tx(tx_hash)
    bad["fee"] = -1  # admission refusal → every retry fails
    pool.seed_requeue_outbox(CHAIN, tx_hash, bad)

    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET attempts=24 WHERE chain_id=? AND tx_hash=?",
        (CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()

    # One pass burns the last attempt on the admission refusal; the next
    # pass sees attempts+1 > max_attempts and archives.
    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _outbox_rows(db_path)[0][1] == 25
    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _outbox_rows(db_path) == []
    assert _dead_letter_rows(db_path) == [(tx_hash,)]


def test_pending_tx_content_resolution(tmp_path):
    """Seed-by-hash resolves content from the pending mempool entry."""
    pool, _ = _pool(tmp_path)
    tx_hash = pool.add(_tx("0x" + "44" * 32), chain_id=CHAIN)
    content = pool.pending_tx_content(CHAIN, tx_hash)
    assert isinstance(content, dict)
    assert content["type"] == "TRANSFER"
    assert pool.pending_tx_content(CHAIN, "0x" + "55" * 32) is None


def test_route_gate_confirm_and_resolution(tmp_path, monkeypatch):
    """Route pins: disabled → 403, confirm=false → 400, unknown hash → 404,
    enabled+confirm seeds and reports the content source."""
    pool, db_path = _pool(tmp_path)
    monkeypatch.setattr(mempool_module, "_MEMPOOL", pool)
    monkeypatch.setattr(settings, "mempool_requeue_seed_enabled", False)

    with pytest.raises(HTTPException) as exc:
        seed_requeue_outbox_route(None, SeedRequeueOutboxRequest(tx_hash="0x" + "66" * 32, chain_id=CHAIN, confirm=True))
    assert exc.value.status_code == 403
    assert _outbox_rows(db_path) == []

    monkeypatch.setattr(settings, "mempool_requeue_seed_enabled", True)
    with pytest.raises(HTTPException) as exc:
        seed_requeue_outbox_route(None, SeedRequeueOutboxRequest(tx_hash="0x" + "66" * 32, chain_id=CHAIN, confirm=False))
    assert exc.value.status_code == 400

    # Unknown tx_hash with no content and nothing pooled/sealed → 404.
    with pytest.raises(HTTPException) as exc:
        seed_requeue_outbox_route(None, SeedRequeueOutboxRequest(tx_hash="0x" + "66" * 32, chain_id=CHAIN, confirm=True))
    assert exc.value.status_code == 404

    # Explicit content seeds even when nothing resolves.
    result = seed_requeue_outbox_route(
        None,
        SeedRequeueOutboxRequest(tx_hash="0x" + "66" * 32, chain_id=CHAIN, confirm=True, content=_tx("0x" + "66" * 32)),
    )
    assert result["seeded"] is True
    assert result["content_source"] == "explicit"
    assert _outbox_rows(db_path) == [("0x" + "66" * 32, 0, "operator_seed")]


def test_route_resolves_pending_mempool_content(tmp_path, monkeypatch):
    """Seed-by-hash with no explicit content picks up the pending entry."""
    pool, db_path = _pool(tmp_path)
    monkeypatch.setattr(mempool_module, "_MEMPOOL", pool)
    monkeypatch.setattr(settings, "mempool_requeue_seed_enabled", True)

    pending_hash = pool.add(_tx("0x" + "77" * 32), chain_id=CHAIN)
    result = seed_requeue_outbox_route(None, SeedRequeueOutboxRequest(tx_hash=pending_hash, chain_id=CHAIN, confirm=True))
    assert result["seeded"] is True
    assert result["content_source"] == "mempool"
    rows = _outbox_rows(db_path)
    assert len(rows) == 1 and rows[0][0] == pending_hash


def test_seed_is_idempotent_upsert(tmp_path):
    """Re-seeding the same hash refreshes content/error without duplicating
    the row — mirrors record_requeue_failure's upsert contract."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "88" * 32
    pool.seed_requeue_outbox(CHAIN, tx_hash, _tx(tx_hash), error="first")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET attempts=3, created_at=? WHERE chain_id=? AND tx_hash=?",
        (time.time() - 10, CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()

    pool.seed_requeue_outbox(CHAIN, tx_hash, _tx(tx_hash), error="second")
    rows = _outbox_rows(db_path)
    assert len(rows) == 1
    assert rows[0][1] == 3  # attempts preserved — reseed is not a fresh budget
    assert rows[0][2] == "second"


def test_outbox_content_roundtrips_json(tmp_path):
    """The stored canonical JSON re-parses to the same tx object the retry
    path feeds to add()."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "99" * 32
    content = _tx(tx_hash)
    content["memo"] = "seeded"
    pool.seed_requeue_outbox(CHAIN, tx_hash, content)

    conn = sqlite3.connect(db_path)
    raw = conn.execute(
        "SELECT content FROM mempool_requeue_outbox WHERE chain_id=? AND tx_hash=?",
        (CHAIN, tx_hash),
    ).fetchone()[0]
    conn.close()
    assert json.loads(raw) == content
