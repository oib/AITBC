"""#4884 — operator requeue path for mempool abort-requeue dead letters.

The #4659 outbox used to drop rows at max-attempts/TTL — the payload and its
exhaustion history were gone with no recovery path. Rows now archive to
``mempool_requeue_dead_letter``; this file pins the recovery contract:

- inspect is read-only and returns payload + terminal reason;
- requeue is deliberate — ``confirm`` is mandatory at every layer
  (mempool method, RPC body, CLI flag);
- a requeued row returns to the outbox and is admitted ONLY through the
  normal ``retry_requeue_outbox`` → ``add`` path — nothing auto-admits;
- an unknown ``tx_hash`` is a 404/KeyError, never a silent create.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

import aitbc_chain.mempool as mempool_module
from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.rpc.routers.mempool_requeue import (
    RequeueDeadLetterRequest,
    list_dead_letter_route,
    requeue_dead_letter_route,
)

CHAIN = "deadletter-test"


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


def _dead_letter_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT tx_hash, terminal_reason, attempts FROM mempool_requeue_dead_letter ORDER BY tx_hash"
        ).fetchall()
    finally:
        conn.close()


def _outbox_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT tx_hash, attempts FROM mempool_requeue_outbox ORDER BY tx_hash").fetchall()
    finally:
        conn.close()


def _archive(pool: DatabaseMempool, db_path: Path, tx_hash: str) -> None:
    """Drive one parked tx through the real exhaustion path into dead-letter."""
    pool.record_requeue_failure(CHAIN, tx_hash, _tx(tx_hash), "store down")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET attempts=25 WHERE chain_id=? AND tx_hash=?",
        (CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()
    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _dead_letter_rows(db_path) != []


def test_archive_inspect_requeue_then_normal_admission(tmp_path):
    """The full recovery loop: archive → inspect → deliberate requeue →
    admission through the normal add path on the next selection."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "88" * 32
    _archive(pool, db_path, tx_hash)

    # Inspect — read-only, payload and exhaustion history intact.
    rows = pool.list_requeue_dead_letters(CHAIN)
    assert len(rows) == 1
    row = rows[0]
    assert row["tx_hash"] == tx_hash
    assert row["terminal_reason"] == "max_attempts"
    assert row["attempts"] >= 25
    assert row["content"]["tx_hash"] == tx_hash
    assert row["content"]["type"] == "TRANSFER"
    assert row["archived_at"] > 0

    # Deliberate requeue — moves back to the outbox with a fresh clock.
    result = pool.requeue_dead_letter(CHAIN, tx_hash, confirm=True)
    assert result["requeued"] is True
    assert result["terminal_reason"] == "max_attempts"
    assert _dead_letter_rows(db_path) == []
    outbox = _outbox_rows(db_path)
    assert len(outbox) == 1
    assert outbox[0][0] == tx_hash
    assert outbox[0][1] == 0  # attempts reset — fresh admission budget

    # Normal admission — the next selection runs full add(), nothing else.
    assert pool.retry_requeue_outbox(CHAIN) == 1
    assert {t.tx_hash for t in pool.list_transactions(CHAIN)} == {tx_hash}
    assert _outbox_rows(db_path) == []


def test_dead_letter_never_auto_admits(tmp_path):
    """Negative proof: an archived row is inert — retry passes never scan it,
    the mempool stays empty, and only an explicit confirmed requeue revives it."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "99" * 32
    _archive(pool, db_path, tx_hash)

    # Selections keep running; the dead-letter row is never touched.
    for _ in range(3):
        assert pool.retry_requeue_outbox(CHAIN) == 0
    assert pool.list_transactions(CHAIN) == []
    assert _outbox_rows(db_path) == []
    assert len(_dead_letter_rows(db_path)) == 1

    # Requeue without confirm is refused at the API boundary.
    with pytest.raises(ValueError, match="confirm"):
        pool.requeue_dead_letter(CHAIN, tx_hash)
    assert len(_dead_letter_rows(db_path)) == 1
    assert pool.list_transactions(CHAIN) == []

    # Unknown hash is an error, not a silent create.
    with pytest.raises(KeyError):
        pool.requeue_dead_letter(CHAIN, "0x" + "77" * 32, confirm=True)

    # Even the confirmed path admits nothing by itself — only the outbox
    # retry does, and only through full add() admission.
    pool.requeue_dead_letter(CHAIN, tx_hash, confirm=True)
    assert pool.list_transactions(CHAIN) == []
    assert _outbox_rows(db_path) != []


def test_requeue_resets_ttl_clock(tmp_path):
    """A requeued row gets a fresh created_at — an ancient dead-letter must
    not re-archive on its very next selection pass."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "aa" * 32
    pool.record_requeue_failure(CHAIN, tx_hash, _tx(tx_hash), "store down")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET created_at=? WHERE chain_id=? AND tx_hash=?",
        (time.time() - 7200, CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()
    assert pool.retry_requeue_outbox(CHAIN) == 0  # TTL archive
    assert len(_dead_letter_rows(db_path)) == 1

    pool.requeue_dead_letter(CHAIN, tx_hash, confirm=True)
    # Fresh clock: the next pass attempts admission (fails under no store
    # error it would succeed — here admission succeeds) rather than re-archiving.
    assert pool.retry_requeue_outbox(CHAIN) == 1
    assert {t.tx_hash for t in pool.list_transactions(CHAIN)} == {tx_hash}


def test_list_requeue_dead_letters_is_read_only(tmp_path):
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "bb" * 32
    _archive(pool, db_path, tx_hash)
    before = _dead_letter_rows(db_path)
    pool.list_requeue_dead_letters(CHAIN)
    pool.list_requeue_dead_letters(CHAIN, limit=1)
    assert _dead_letter_rows(db_path) == before
    assert _outbox_rows(db_path) == []


def test_rpc_routes_confirm_gate_and_unknown_hash(tmp_path, monkeypatch):
    """Route-level pins: the HTTP surface enforces the same contract —
    confirm=false is a 400, unknown tx_hash a 404, confirm=true readmits."""
    pool, db_path = _pool(tmp_path)
    monkeypatch.setattr(mempool_module, "_MEMPOOL", pool)
    tx_hash = "0x" + "cc" * 32
    _archive(pool, db_path, tx_hash)

    listed = list_dead_letter_route(None, chain_id=CHAIN)
    assert listed["count"] == 1
    assert listed["dead_letters"][0]["tx_hash"] == tx_hash

    with pytest.raises(HTTPException) as exc:
        requeue_dead_letter_route(None, RequeueDeadLetterRequest(tx_hash=tx_hash, chain_id=CHAIN, confirm=False))
    assert exc.value.status_code == 400
    assert len(_dead_letter_rows(db_path)) == 1

    with pytest.raises(HTTPException) as exc:
        requeue_dead_letter_route(None, RequeueDeadLetterRequest(tx_hash="0x" + "dd" * 32, chain_id=CHAIN, confirm=True))
    assert exc.value.status_code == 404

    result = requeue_dead_letter_route(None, RequeueDeadLetterRequest(tx_hash=tx_hash, chain_id=CHAIN, confirm=True))
    assert result["requeued"] is True
    assert _dead_letter_rows(db_path) == []
    assert pool.retry_requeue_outbox(CHAIN) == 1
    assert {t.tx_hash for t in pool.list_transactions(CHAIN)} == {tx_hash}
