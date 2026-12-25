"""#3404 pins — a paid grant must count as a prior grant forever.

``has_prior_grant`` filtered on ``_unexpired()`` alone, so an APPROVED row
that was actually PAID (``transaction_hash`` set) stopped counting once
``expires_at`` passed — roughly a day — and the same wallet or sender
collected a fresh automatic grant daily. The WS path
(``_has_received_initial_coins``) already counts APPROVED rows forever.

The fix counts a prior grant as APPROVED AND (unexpired OR paid): an
expired *unexecuted* approval still does not count (#1579 — it can never
be spent), while a paid row counts permanently.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent_app.services import coin_request_policy
from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus

WALLET = "0xe0383C465aF763F2489B61Ec169bB06E485DAB95"
OTHER_WALLET = "0x335de516468598827245e10094A9c014F4894a02"
GRANT = coin_request_policy.DEFAULT_AUTO_APPROVE_MAX
PAID_HASH = "0x" + "2d" * 32


@pytest.fixture
def session(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coin_requests.db"))
    monkeypatch.setattr(agent_db, "_engine", None)
    monkeypatch.setattr(agent_db, "_SessionLocal", None)
    agent_db.init_db()
    with agent_db.get_db_session() as open_session:
        yield open_session
    agent_db._engine = None
    agent_db._SessionLocal = None


def _row(
    session,
    request_id: str,
    sender: str,
    wallet: str,
    *,
    paid: bool,
    expired: bool,
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        CoinRequest(
            id=request_id,
            sender=sender,
            recipient="hub-coordinator",
            amount=GRANT,
            wallet_address=wallet,
            status=CoinRequestStatus.APPROVED,
            approval_mode="automatic",
            approved_by="coin-request-policy",
            created_at=now - timedelta(days=3),
            expires_at=now - timedelta(days=1) if expired else now + timedelta(days=1),
            transaction_hash=PAID_HASH if paid else None,
            # #5171: cross-sender/cross-pair attribution now holds only for
            # proven rows — see test_coin_request_policy_prior_grant.py.
            sender_proven=1,
        )
    )
    session.flush()


# --- the reported bug ------------------------------------------------------------


def test_expired_paid_grant_still_blocks_same_wallet(session) -> None:
    """The daily re-grant: paid >24h ago, same destination, new sender name."""
    _row(session, "req-old", "follower", WALLET, paid=True, expired=True)

    status, reason = coin_request_policy.decide(session, "renamed-agent", GRANT, WALLET, sender_proven=1)

    assert status == CoinRequestStatus.PENDING
    assert WALLET in reason


def test_expired_paid_grant_still_blocks_same_sender(session) -> None:
    """The sender clause counts paid rows forever too — a paid grant to a
    *different* wallet still bars the same sender asking again."""
    _row(session, "req-old", "follower", WALLET, paid=True, expired=True)

    status, _ = coin_request_policy.decide(session, "follower", GRANT, OTHER_WALLET, sender_proven=1)

    assert status == CoinRequestStatus.PENDING


# --- what must not change ---------------------------------------------------------


def test_expired_unpaid_approval_does_not_block(session) -> None:
    """#1579 carve-out preserved: an approval that expired before anyone
    executed it can never be spent — it must not block the pair forever."""
    _row(session, "req-old", "follower", WALLET, paid=False, expired=True)

    status, _ = coin_request_policy.decide(session, "renamed-agent", GRANT, WALLET, sender_proven=1)

    assert status == CoinRequestStatus.APPROVED


def test_expired_paid_grant_does_not_block_unrelated_pair(session) -> None:
    _row(session, "req-old", "follower", WALLET, paid=True, expired=True)

    status, _ = coin_request_policy.decide(session, "brand-new", GRANT, OTHER_WALLET, sender_proven=1)

    assert status == CoinRequestStatus.APPROVED


def test_inflight_claim_marker_counts_as_paid(session) -> None:
    """A ``claiming:`` transaction_hash is money committing — an expired row
    holding one still counts as a prior grant."""
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        CoinRequest(
            id="req-claiming",
            sender="follower",
            recipient="hub-coordinator",
            amount=GRANT,
            wallet_address=WALLET,
            status=CoinRequestStatus.APPROVED,
            approval_mode="automatic",
            approved_by="coin-request-policy",
            created_at=now - timedelta(days=3),
            expires_at=now - timedelta(days=1),
            transaction_hash="claiming:2026-01-01T00:00:00+00:00:nonce=3",
            sender_proven=1,
        )
    )
    session.flush()

    status, _ = coin_request_policy.decide(session, "renamed-agent", GRANT, WALLET, sender_proven=1)

    assert status == CoinRequestStatus.PENDING
