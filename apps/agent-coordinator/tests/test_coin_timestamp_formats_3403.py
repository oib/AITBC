"""#3403 pins: coin_requests.created_at/expires_at must compare correctly
across BOTH timestamp encodings.

Pre-fix the WS raw-SQL writer stored isoformat 'T' rows while the ORM stores
'YYYY-MM-DD HH:MM:SS.ffffff'. Every budget/expiry comparison was a raw TEXT
compare, so 'T' rows sorted after every same-day ' ' row: the WS hourly gate
ignored /register grants and the ORM daily gate over-counted WS rows — the
shared faucet could pay ~2x its cap. Now all comparisons go through
julianday(), new WS writes use the ORM encoding, and a one-time UPDATE
rewrites legacy 'T' rows.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta


from aitbc.db import agent_db
from aitbc.db.agent_db import NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL
from aitbc.models import CoinRequest, CoinRequestStatus

from agent_app.services import coin_request_policy


def _raw_db(tmp_path) -> str:
    return str(tmp_path / "coins.db")


def _insert_raw(
    db: str,
    *,
    created_at: str,
    expires_at: str,
    amount: int = 100,
    status: str = "APPROVED",
    transaction_hash: str | None = None,
) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS coin_requests (id TEXT, sender TEXT, recipient TEXT, amount INTEGER, "
        "wallet_address TEXT, status TEXT, approval_mode TEXT, approved_by TEXT, approved_at TEXT, "
        "created_at TEXT, expires_at TEXT, transaction_hash TEXT, audit_log TEXT, "
        "rejection_reason TEXT, signed_transaction TEXT, executed_at TEXT)"
    )
    conn.execute(
        "INSERT INTO coin_requests (id, sender, recipient, amount, wallet_address, status, approval_mode, "
        "created_at, expires_at, transaction_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            f"r-{created_at}-{amount}",
            "s",
            "r",
            amount,
            "0xw",
            status,
            "automatic",
            created_at,
            expires_at,
            transaction_hash,
        ),
    )
    conn.commit()
    conn.close()


def test_mixed_encodings_count_in_ws_budget_gate(tmp_path):
    """The live WS claim budget gate must see 'T' AND ' ' rows.

    #3415 deleted the dead ``agent_db_granted_since`` helper this pin used to
    call directly; the pin now drives ``_claim_budget_gate`` — the raw-SQL
    ``_spent`` sum inside the fused BEGIN IMMEDIATE claim — and reads the
    ``coin_request_auto_granted_window`` gauges it publishes.
    """
    from agent_app.monitoring.prometheus_metrics import metrics_registry
    from agent_app.websocket import agent_stream_coins

    db = _raw_db(tmp_path)
    now = datetime.now(UTC).replace(tzinfo=None)
    hour_ago = (now - timedelta(minutes=30)).isoformat()  # 'T' encoding, inside the hour
    space_ts = (now - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S.%f")  # ORM encoding
    # #4223: the shared budget predicate counts only paid/in-flight rows, so
    # both fixtures carry a transaction_hash — the pin is about timestamp
    # encodings, not payment state.
    _insert_raw(
        db,
        created_at=hour_ago,
        expires_at=(now + timedelta(hours=20)).isoformat(),
        amount=100,
        transaction_hash="0x" + "ab" * 32,
    )
    _insert_raw(
        db,
        created_at=space_ts,
        expires_at=(now + timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S.%f"),
        amount=200,
        transaction_hash="0x" + "cd" * 32,
    )

    conn = sqlite3.connect(db)
    try:
        agent_stream_coins._claim_budget_gate(
            conn,
            1,
            (now - timedelta(hours=1)).isoformat(),
            (now - timedelta(hours=24)).isoformat(),
        )
    finally:
        conn.close()

    gauge = metrics_registry.gauge("coin_request_auto_granted_window", "", ["window"])
    # #5170: each counted row also contributes the per-grant transaction fee.
    from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

    expected = float(300 + 2 * int(DEFAULT_TX_FEE_UNITS))
    assert gauge.get_value(window="hourly") == expected
    assert gauge.get_value(window="daily") == expected


def test_mixed_encodings_count_in_orm_budget_gate(monkeypatch, tmp_path):
    """_auto_granted_since (the /register-side ORM query) must see both too."""
    monkeypatch.setenv("AGENT_DB_PATH", _raw_db(tmp_path))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    now = datetime.now(UTC).replace(tzinfo=None)
    with agent_db.get_db_session() as session:
        # ORM-written row (space encoding via the DateTime column)
        session.add(
            CoinRequest(
                id="orm-1",
                sender="s",
                recipient="r",
                amount=100,
                wallet_address="0xw",
                status=CoinRequestStatus.APPROVED,
                approval_mode="automatic",
                transaction_hash="0x" + "ab" * 32,
                created_at=now - timedelta(minutes=20),
                expires_at=now + timedelta(hours=20),
            )
        )
    # Legacy WS 'T' row written around the ORM row. #3401's pay-time budget
    # only counts rows with transaction_hash set, so both fixtures must carry one.
    _insert_raw(
        _raw_db(tmp_path),
        created_at=(now - timedelta(minutes=30)).isoformat(),
        expires_at=(now + timedelta(hours=20)).isoformat(),
        amount=200,
        transaction_hash="claiming:legacy-ws",
    )

    with agent_db.get_db_session() as session:
        spent = coin_request_policy._auto_granted_since(session, now - timedelta(hours=1))
    # #5170: plus the per-grant transaction fee on each counted row.
    from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

    assert spent == 300 + 2 * int(DEFAULT_TX_FEE_UNITS)


def test_unexpired_sees_t_encoded_expiry(monkeypatch, tmp_path):
    """A 'T'-encoded expires_at in the future must count as unexpired —
    pre-fix the TEXT compare could expire it early or keep it forever."""
    monkeypatch.setenv("AGENT_DB_PATH", _raw_db(tmp_path))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()

    now = datetime.now(UTC).replace(tzinfo=None)
    _insert_raw(
        _raw_db(tmp_path),
        created_at=(now - timedelta(hours=2)).isoformat(),
        expires_at=(now + timedelta(hours=2)).isoformat(),  # future, 'T' encoding
        amount=100,
    )
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id.like("r-%")).one()
        assert row is not None
        # julianday compare inside _unexpired: future 'T' expiry -> unexpired
        from sqlalchemy import select

        stmt = select(CoinRequest).where(coin_request_policy._unexpired())
        found = session.execute(stmt).scalars().all()
        assert any(r.id.startswith("r-") for r in found)


def test_timestamp_migration_rewrites_t_rows(tmp_path):
    """The one-time UPDATE converges stored encodings to the ORM form."""
    db = _raw_db(tmp_path)
    now = datetime.now(UTC).replace(tzinfo=None)
    t_ts = now.isoformat()
    space_ts = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    _insert_raw(db, created_at=t_ts, expires_at=t_ts, amount=1)
    conn = sqlite3.connect(db)
    conn.execute(NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL)
    conn.commit()
    row = conn.execute("SELECT created_at, expires_at FROM coin_requests").fetchone()
    conn.close()
    assert "T" not in row[0] and row[0] == space_ts
    assert "T" not in row[1]
