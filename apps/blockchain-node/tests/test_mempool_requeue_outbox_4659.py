"""#4659 — durable recovery for failed proposal-abort requeues.

#4607 requeues drained-but-unsealed mempool txs on proposal abort, but a
failing ``mempool.add()`` only logged a warning — a transient store error
still lost the transaction (the Audit Director's P2 residual). The
``mempool_requeue_outbox`` table parks the tx durably; the next proposal
selection retries it through full ``add`` admission, and rows drop after
``mempool_requeue_outbox_max_attempts`` failed retries or the TTL so
permanent admission refusals cannot squat forever.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.metrics import metrics_registry

CHAIN = "requeue-outbox-test"
GAUGE = "mempool_requeue_outbox_pending_requeue_outbox_test"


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
        return conn.execute("SELECT tx_hash, attempts, created_at FROM mempool_requeue_outbox ORDER BY tx_hash").fetchall()
    finally:
        conn.close()


def test_failed_requeue_parks_and_next_selection_readmits(tmp_path):
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "11" * 32
    content = _tx(tx_hash)

    pool.record_requeue_failure(CHAIN, tx_hash, content, "simulated store error")

    assert pool.list_transactions(CHAIN) == []
    assert len(_outbox_rows(db_path)) == 1

    assert pool.retry_requeue_outbox(CHAIN) == 1

    assert {t.tx_hash for t in pool.list_transactions(CHAIN)} == {tx_hash}
    assert _outbox_rows(db_path) == []


def test_record_is_idempotent_per_tx_hash(tmp_path):
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "22" * 32
    content = _tx(tx_hash)

    pool.record_requeue_failure(CHAIN, tx_hash, content, "first")
    pool.record_requeue_failure(CHAIN, tx_hash, content, "second")

    rows = _outbox_rows(db_path)
    assert len(rows) == 1


def test_retry_failure_bumps_attempts_then_drops(tmp_path, monkeypatch):
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "33" * 32
    pool.record_requeue_failure(CHAIN, tx_hash, _tx(tx_hash), "store down")

    def _boom(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(pool, "add", _boom)

    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _outbox_rows(db_path)[0][1] == 1

    # Park the row at the attempts cap: the next selection drops it without
    # another admission attempt.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET attempts=25 WHERE chain_id=? AND tx_hash=?",
        (CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()

    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _outbox_rows(db_path) == []
    conn = sqlite3.connect(db_path)
    dl = conn.execute("SELECT tx_hash, terminal_reason FROM mempool_requeue_dead_letter").fetchall()
    conn.close()
    assert len(dl) == 1
    assert dl[0][0] == tx_hash
    assert pool.list_transactions(CHAIN) == []


def test_retry_drops_expired_rows(tmp_path):
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "44" * 32
    pool.record_requeue_failure(CHAIN, tx_hash, _tx(tx_hash), "store down")

    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE mempool_requeue_outbox SET created_at=? WHERE chain_id=? AND tx_hash=?",
        (time.time() - 7200, CHAIN, tx_hash),
    )
    conn.commit()
    conn.close()

    # TTL (3600s) exceeded — archived to dead-letter even though admission would succeed.
    assert pool.retry_requeue_outbox(CHAIN) == 0
    assert _outbox_rows(db_path) == []
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM mempool_requeue_dead_letter").fetchone()[0] == 1
    conn.close()
    assert pool.list_transactions(CHAIN) == []


def test_retry_uses_full_admission(tmp_path):
    """A parked tx is not blindly re-inserted: ``add`` re-runs admission, so
    a tx that sealed or was outbid while parked is refused, not duplicated."""
    pool, db_path = _pool(tmp_path)
    tx_hash = "0x" + "55" * 32
    pool.record_requeue_failure(CHAIN, tx_hash, _tx(tx_hash), "store down")

    calls = []

    def _refuse(tx, chain_id=None, tx_hash=None, **kw):
        calls.append(tx_hash)
        raise ValueError("transaction already sealed on chain")

    real_add = pool.add
    pool.add = _refuse  # type: ignore[method-assign]
    try:
        assert pool.retry_requeue_outbox(CHAIN) == 0
    finally:
        pool.add = real_add  # type: ignore[method-assign]

    assert calls == [tx_hash]
    # Refused rows stay parked — bounded by attempts/TTL, never force-inserted.
    assert len(_outbox_rows(db_path)) == 1
    assert pool.list_transactions(CHAIN) == []


def _pending_gauge() -> float | None:
    for line in metrics_registry.render_prometheus().splitlines():
        if line.startswith(GAUGE + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def test_pending_gauge_tracks_outbox_depth(tmp_path):
    """#4704: backlog must be observable — the pending gauge reflects parks
    and drains so an alert can fire on a growing outbox."""
    pool, _db_path = _pool(tmp_path)

    pool.record_requeue_failure(CHAIN, "0x" + "66" * 32, _tx("0x" + "66" * 32), "store down")
    assert _pending_gauge() == 1.0

    pool.record_requeue_failure(CHAIN, "0x" + "77" * 32, _tx("0x" + "77" * 32), "store down")
    assert _pending_gauge() == 2.0

    assert pool.retry_requeue_outbox(CHAIN) == 2
    assert _pending_gauge() == 0.0
