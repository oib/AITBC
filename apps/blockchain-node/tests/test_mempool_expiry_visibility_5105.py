"""#5105 — expired mempool entries must stay answerable (AUDIT-BN-POOL-EXPIRY-SILENT-1).

Pre-fix, ``evict_expired`` deleted aged rows returning only a count: the hash,
sender and type went nowhere, so an operator asked "what happened to
transaction X" had no answer — this is how the #5084 releases disappeared.
The fix mirrors the #4884/#4985 dead-letter pattern:

- the database backend archives every expired row into
  ``mempool_requeue_dead_letter`` with ``terminal_reason="expired"``,
  content preserved, ``created_at`` carrying the entry's original
  ``received_at`` — queryable through the existing
  ``aitbc node mempool dead-letter`` / RPC surface and resurrectable
  through the deliberate operator requeue;
- both backends log each evicted entry at WARNING naming hash, type,
  sender and nonce.

Pins here drive the real ``evict_expired`` on both backends.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest

from aitbc_chain.mempool import DatabaseMempool, InMemoryMempool

CHAIN = "expiry-test"
TTL = 3600.0


def _tx(tx_hash: str, nonce: int = 0, sender: str = "0x" + "aa" * 20) -> dict:
    return {
        "tx_hash": tx_hash,
        "from": sender,
        "to": "0x" + "bb" * 20,
        "type": "TRANSFER",
        "amount": 1,
        "fee": 1,
        "nonce": nonce,
    }


def _pool(tmp_path: Path) -> tuple[DatabaseMempool, Path]:
    db_path = tmp_path / "mempool.db"
    return DatabaseMempool(f"sqlite:///{db_path}", max_size=100, min_fee=0), db_path


def _dead_letter_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT tx_hash, content, created_at, attempts, terminal_reason FROM mempool_requeue_dead_letter ORDER BY tx_hash"
        ).fetchall()
    finally:
        conn.close()


def _seed_aged(pool: DatabaseMempool, tx_hash: str, age: float, nonce: int = 0) -> float:
    """Admit a tx, then back-date its received_at so it is ``age`` seconds old."""
    tx = _tx(tx_hash, nonce=nonce)
    pool.add(tx, CHAIN, tx_hash)
    db_url = pool._db_url
    db_path = db_url.removeprefix("sqlite:///")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE mempool SET received_at=? WHERE chain_id=? AND tx_hash=?",
            (time.time() - age, CHAIN, tx_hash),
        )
        conn.commit()
    finally:
        conn.close()
    return time.time() - age


# ---------------------------------------------------------------- defect pins


def test_expired_db_entry_is_dead_lettered_with_content(tmp_path: Path) -> None:
    """Defect: eviction archives the row, content intact, received_at as created_at."""
    pool, db_path = _pool(tmp_path)
    seeded_at = _seed_aged(pool, "0xdead01", TTL + 100)
    removed = pool.evict_expired(TTL)
    assert removed == 1
    rows = _dead_letter_rows(db_path)
    assert len(rows) == 1, "expired entry must land in the dead-letter store — pre-fix nothing is kept"
    tx_hash, content, created_at, attempts, terminal_reason = rows[0]
    assert tx_hash == "0xdead01"
    assert terminal_reason == "expired"
    assert attempts == 0
    assert abs(created_at - seeded_at) < 2.0, "created_at must carry the entry's received_at, not the eviction time"
    payload = json.loads(content)
    assert payload["type"] == "TRANSFER"
    assert payload["from"] == "0x" + "aa" * 20


def test_expired_db_entry_warning_names_hash_sender_nonce_type(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Defect: each eviction is WARNING-logged with hash, type, sender and nonce."""
    pool, _ = _pool(tmp_path)
    _seed_aged(pool, "0xdead02", TTL + 100, nonce=7)
    with caplog.at_level(logging.WARNING):
        pool.evict_expired(TTL)
    lines = [r.getMessage() for r in caplog.records if "0xdead02" in r.getMessage()]
    assert lines, "no WARNING names the evicted hash — pre-fix the entry vanishes untraced"
    line = lines[0]
    assert "TRANSFER" in line, f"type missing from the eviction line: {line}"
    assert "0x" + "aa" * 20 in line, f"sender missing from the eviction line: {line}"
    assert "7" in line, f"nonce missing from the eviction line: {line}"


def test_expired_memory_entry_warning_names_hash_sender_nonce_type(caplog: pytest.LogCaptureFixture) -> None:
    """Defect, memory backend: same per-entry WARNING (no durable store exists there)."""
    pool = InMemoryMempool(max_size=100, min_fee=0)
    tx = _tx("0xdead03", nonce=3)
    pool.add(tx, CHAIN, "0xdead03")
    entry = pool._transactions[CHAIN]["0xdead03"]
    object.__setattr__(entry, "received_at", time.time() - TTL - 100)
    with caplog.at_level(logging.WARNING):
        removed = pool.evict_expired(TTL)
    assert removed == 1
    lines = [r.getMessage() for r in caplog.records if "0xdead03" in r.getMessage()]
    assert lines, "memory-backend eviction is silent about the hash — pre-fix shape"
    assert "TRANSFER" in lines[0]


def test_expired_dead_letter_visible_in_operator_listing(tmp_path: Path) -> None:
    """Defect end-to-end: the expired row answers through the operator inspect surface."""
    pool, _ = _pool(tmp_path)
    _seed_aged(pool, "0xdead04", TTL + 100)
    pool.evict_expired(TTL)
    listing = pool.list_requeue_dead_letters(CHAIN)
    assert any(row["tx_hash"] == "0xdead04" for row in listing), (
        "an operator running the dead-letter inspect must see the expired row — pre-fix the store is empty"
    )


# ---------------------------------------------------------------- control pins


def test_fresh_entries_untouched_no_archive(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    pool, db_path = _pool(tmp_path)
    tx = _tx("0xfresh01")
    pool.add(tx, CHAIN, "0xfresh01")
    with caplog.at_level(logging.WARNING):
        removed = pool.evict_expired(TTL)
    assert removed == 0
    assert pool.pending_tx_hashes(CHAIN) == {"0xfresh01"}
    assert _dead_letter_rows(db_path) == []
    assert not [r for r in caplog.records if "0xfresh01" in r.getMessage()]


def test_reserved_entry_not_evicted_not_archived(tmp_path: Path) -> None:
    """#1300 protection preserved: a live-reserved row mid-attempt is neither evicted nor archived."""
    pool, db_path = _pool(tmp_path)
    _seed_aged(pool, "0xresvd01", TTL + 100)
    # Live reservation: owner-held, far-future expiry.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO mempool_reservation (chain_id, tx_hash, owner_id, attempt_seq, reserved_at, expires_at, state) "
            "VALUES (?,?,?,?,?,?,?)",
            (CHAIN, "0xresvd01", "owner-1", 1, time.time(), time.time() + 600, "reserved"),
        )
        conn.commit()
    finally:
        conn.close()
    removed = pool.evict_expired(TTL)
    assert removed == 0
    assert pool.pending_tx_hashes(CHAIN) == {"0xresvd01"}
    assert _dead_letter_rows(db_path) == []


def test_eviction_count_contract_unchanged(tmp_path: Path) -> None:
    pool, _ = _pool(tmp_path)
    _seed_aged(pool, "0xdead10", TTL + 100)
    _seed_aged(pool, "0xdead11", TTL + 200, nonce=1)
    fresh = _tx("0xfresh10", nonce=2)
    pool.add(fresh, CHAIN, "0xfresh10")
    assert pool.evict_expired(TTL) == 2
    assert pool.pending_tx_hashes(CHAIN) == {"0xfresh10"}


def test_evicted_rows_actually_removed_from_pool(tmp_path: Path) -> None:
    """Harness wiring control: eviction still deletes — the archive is a copy, not a move-away."""
    pool, _ = _pool(tmp_path)
    _seed_aged(pool, "0xdead20", TTL + 100)
    pool.evict_expired(TTL)
    assert pool.pending_tx_hashes(CHAIN) == set()


def test_expired_row_is_operator_requeueable(tmp_path: Path) -> None:
    """The recovery contract: an expired row resurrects through the deliberate operator requeue."""
    pool, db_path = _pool(tmp_path)
    _seed_aged(pool, "0xdead30", TTL + 100)
    pool.evict_expired(TTL)
    pool.requeue_dead_letter(CHAIN, "0xdead30", confirm=True)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT content FROM mempool_requeue_outbox WHERE chain_id=? AND tx_hash=?", (CHAIN, "0xdead30")
        ).fetchone()
        assert row, "requeue must park the row back in the outbox"
    finally:
        conn.close()


def test_repeat_expiry_upserts_never_duplicates(tmp_path: Path) -> None:
    """A hash re-expiring after resurrection updates the dead-letter row — never duplicates it."""
    pool, db_path = _pool(tmp_path)
    _seed_aged(pool, "0xdead31", TTL + 100)
    pool.evict_expired(TTL)
    assert len(_dead_letter_rows(db_path)) == 1
    # Simulate the resurrection cycle: the tx is re-admitted (fresh received_at),
    # ages past the TTL again, and is evicted a second time.
    tx = _tx("0xdead31")
    pool.add(tx, CHAIN, "0xdead31")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool SET received_at=? WHERE chain_id=? AND tx_hash=?", (time.time() - TTL - 60, CHAIN, "0xdead31")
    )
    conn.commit()
    conn.close()
    first_archive = _dead_letter_rows(db_path)[0]
    pool.evict_expired(TTL)
    rows = _dead_letter_rows(db_path)
    assert len(rows) == 1, "a second expiry of the same hash must upsert, not duplicate"
    assert rows[0][0] == "0xdead31"
    assert rows[0][2] == first_archive[2], (
        "upsert preserves the original created_at (first journey start) — a delete+reinsert would carry the second"
    )


def test_archived_row_carries_full_signed_payload(tmp_path: Path) -> None:
    """Resurrection-critical: the archived content is the complete tx, signature included."""
    pool, db_path = _pool(tmp_path)
    tx = _tx("0xdead40")
    tx["signature"] = "0xsig" + "ff" * 32
    pool.add(tx, CHAIN, "0xdead40")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool SET received_at=? WHERE chain_id=? AND tx_hash=?", (time.time() - TTL - 50, CHAIN, "0xdead40")
    )
    conn.commit()
    conn.close()
    pool.evict_expired(TTL)
    rows = _dead_letter_rows(db_path)
    assert len(rows) == 1
    payload = json.loads(rows[0][1])
    assert payload.get("signature") == "0xsig" + "ff" * 32, (
        "an archived row missing its signature can never be resurrected through admission"
    )
