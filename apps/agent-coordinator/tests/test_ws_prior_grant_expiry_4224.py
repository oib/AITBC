"""#4224 pins — the WebSocket prior-grant probes apply /register's expiry rule.

``has_prior_grant`` counts APPROVED AND (unexpired OR paid): an approved
row that expired unpaid can never be spent, so it stops blocking; a paid
row counts forever. Both WS probes — ``_has_received_initial_coins`` and
the first-grant claim's EXISTS probe — counted *every* APPROVED row, so a
wallet whose registered request lapsed read as "already granted" on the
first-grant path and went to the repeat strategy while ``/register`` let
it through.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from agent_app.websocket import agent_stream_coins

SENDER = "agent-4224"
WALLET = "0x" + "ab" * 20
PAID_HASH = "0x" + "cd" * 32


def _db(tmp_path, rows=()):
    """A coin_requests DB; each row is (paid, expired) for SENDER/WALLET."""
    db = tmp_path / "agent.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE coin_requests (id TEXT, sender TEXT, recipient TEXT, amount INTEGER, "
        "wallet_address TEXT, status TEXT, approval_mode TEXT, approved_by TEXT, approved_at TEXT, "
        "created_at TEXT, expires_at TEXT, transaction_hash TEXT, audit_log TEXT)"
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    for i, (paid, expired) in enumerate(rows):
        created = (now - timedelta(days=3)).isoformat()
        expires = (now - timedelta(days=1) if expired else now + timedelta(days=1)).isoformat()
        conn.execute(
            "INSERT INTO coin_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"r{i}",
                SENDER,
                "hub-coordinator",
                1,
                WALLET,
                "APPROVED",
                "automatic",
                "t",
                created,
                created,
                expires,
                PAID_HASH if paid else None,
                "{}",
            ),
        )
    conn.commit()
    conn.close()
    return db


def _point_at(monkeypatch, db):
    monkeypatch.setenv("AGENT_DB_PATH", str(db))
    monkeypatch.setenv("HERMES_DB_PATH", str(db))


@pytest.mark.parametrize(
    "paid,expired,expected",
    [
        (False, False, True),  # unexpired unpaid approval still counts
        (True, False, True),  # unexpired paid counts
        (True, True, True),  # paid counts forever (#3404)
        (False, True, False),  # expired unpaid can never be spent (#1579/#4224)
    ],
)
def test_has_received_initial_coins_applies_the_expiry_rule(monkeypatch, tmp_path, paid, expired, expected):
    _point_at(monkeypatch, _db(tmp_path, rows=[(paid, expired)]))
    assert agent_stream_coins._has_received_initial_coins(SENDER, WALLET) is expected


def test_first_grant_claim_ignores_an_expired_unpaid_approval(monkeypatch, tmp_path):
    """The claim's EXISTS probe must not read an expired-unpaid row as a
    prior grant — the wallet gets its first grant, matching /register."""
    _point_at(monkeypatch, _db(tmp_path, rows=[(False, True)]))
    request_id, outcome, reason = agent_stream_coins._budgeted_claim_coin_request(SENDER, 1, WALLET, first_grant=True)
    assert outcome == "claimed"
    assert request_id is not None
    assert reason is None


def test_first_grant_claim_still_sees_an_expired_paid_grant(monkeypatch, tmp_path):
    """Paid rows count forever on the WS path too (#3404 parity)."""
    _point_at(monkeypatch, _db(tmp_path, rows=[(True, True)]))
    request_id, outcome, reason = agent_stream_coins._budgeted_claim_coin_request(SENDER, 1, WALLET, first_grant=True)
    assert outcome == "prior_grant"
    assert request_id is None
    assert reason is None
