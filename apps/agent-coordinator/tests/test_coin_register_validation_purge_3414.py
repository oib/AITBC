"""#3414 pins: /register validates + canonicalises its fields, and terminal
coin-request rows get a retention purge.

Before this fix ``request_id``/``sender``/``wallet_address``/``recipient``
were stored unbounded and unvalidated: a whitespace-padded ``request_id``
slipped past the idempotency check as a *different* request (double
registration), case-variant wallets forked the comparison, and arbitrary
text landed in the ledger. Terminal rows (REJECTED/EXPIRED/FAILED) also
accumulated forever.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .conftest import API_KEY, PAYOUT, stored_request

from agent_app.lifespan import purge_terminal_coin_requests  # noqa: E402

from aitbc.crypto.signature_recovery import canonical_address  # noqa: E402
from aitbc.db import agent_db  # noqa: E402
from aitbc.models import CoinRequest, CoinRequestStatus  # noqa: E402

WALLET = "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"


def _register(client, key: str | None = API_KEY, **overrides):
    body = {
        "request_id": "req-val-1",
        "sender": "agent-alpha",
        "amount": PAYOUT,
        "wallet_address": WALLET,
    }
    body.update(overrides)
    headers = {"x-api-key": key} if key is not None else {}
    return client.post("/api/v1/agent/coin-requests/register", json=body, headers=headers)


class TestRegisterFieldValidation:
    def test_whitespace_padded_request_id_is_canonicalised(self, bare_client):
        """`' req-1 '` and `'req-1'` are the SAME request — the padding must
        not fork idempotency into a second row."""
        first = _register(bare_client, request_id="  req-pad-1  ")
        assert first.status_code == 200
        assert stored_request("req-pad-1") is not None
        assert stored_request("  req-pad-1  ") is None

        # Same canonical id + same terms → idempotent replay, not a new row.
        replay = _register(bare_client, request_id="req-pad-1")
        assert replay.status_code == 200
        assert replay.json()["already_registered"] is True

    def test_bad_charset_request_id_rejected(self, bare_client):
        for bad in ("bad id", "req\x00null", "", "x" * 200):
            response = _register(bare_client, request_id=bad)
            assert response.status_code == 422, bad

    def test_bad_charset_sender_rejected(self, bare_client):
        response = _register(bare_client, sender="agent with spaces")
        assert response.status_code == 422
        response = _register(bare_client, sender="x" * 200)
        assert response.status_code == 422

    def test_wallet_stored_canonical_eip55(self, bare_client):
        lower = WALLET.lower()
        response = _register(bare_client, wallet_address=lower)
        assert response.status_code == 200
        stored = stored_request("req-val-1")
        assert stored.wallet_address == canonical_address(lower)
        # The response echoes the canonical form too.
        assert response.json()["wallet_address"] == canonical_address(lower)

    def test_case_variant_wallet_replays_idempotently(self, bare_client):
        """A retry spelling the same address differently must hit the
        canonical comparison, not 409 as 'different terms'."""
        first = _register(bare_client, wallet_address=WALLET.lower())
        assert first.status_code == 200
        # Same request_id, same logical wallet in another case → replay OK.
        replay = _register(bare_client, wallet_address=WALLET.upper().replace("X", "x"))
        assert replay.status_code == 200
        assert replay.json()["already_registered"] is True

    def test_non_evm_wallet_rejected(self, bare_client):
        for bad in ("not-an-address", "ait1xyz", "0x1234", ""):
            response = _register(bare_client, wallet_address=bad)
            assert response.status_code == 422, bad

    def test_recipient_validated_and_stripped(self, bare_client):
        response = _register(bare_client, recipient="  hub-coordinator  ")
        assert response.status_code == 200
        assert stored_request("req-val-1").recipient == "hub-coordinator"
        response = _register(bare_client, request_id="req-val-2", recipient="bad recipient!")
        assert response.status_code == 422


class TestTerminalPurge:
    def _row(self, session, rid: str, status: CoinRequestStatus, age_days: float, tx_hash: str | None = None):
        now = datetime.now(UTC).replace(tzinfo=None)
        session.add(
            CoinRequest(
                id=rid,
                sender="agent-purge",
                recipient="hub",
                amount=PAYOUT,
                wallet_address=WALLET,
                status=status,
                approval_mode="manual",
                created_at=now - timedelta(days=age_days),
                expires_at=now - timedelta(days=age_days) + timedelta(hours=24),
                transaction_hash=tx_hash,
            )
        )

    def test_only_old_terminal_rows_without_tx_hash_are_deleted(self, coin_request_env):
        with agent_db.get_db_session() as session:
            self._row(session, "p-old-rejected", CoinRequestStatus.REJECTED, 60)
            self._row(session, "p-old-expired", CoinRequestStatus.EXPIRED, 60)
            self._row(session, "p-old-failed", CoinRequestStatus.FAILED, 60)
            self._row(session, "p-recent-rejected", CoinRequestStatus.REJECTED, 5)
            self._row(session, "p-old-approved", CoinRequestStatus.APPROVED, 60)  # non-terminal
            self._row(session, "p-old-pending", CoinRequestStatus.PENDING, 60)  # non-terminal
            self._row(session, "p-old-exec", CoinRequestStatus.EXPIRED, 60, tx_hash="0x" + "ab" * 32)  # paid record
            session.commit()

            deleted = purge_terminal_coin_requests(session, retention_days=30)
            session.commit()

        assert deleted == 3
        with agent_db.get_db_session() as session:
            remaining = {r.id for r in session.query(CoinRequest).all()}
        assert remaining == {
            "p-recent-rejected",
            "p-old-approved",
            "p-old-pending",
            "p-old-exec",
        }

    def test_zero_retention_disables(self, coin_request_env):
        with agent_db.get_db_session() as session:
            self._row(session, "p-z-old", CoinRequestStatus.EXPIRED, 400)
            session.commit()
            assert purge_terminal_coin_requests(session, retention_days=0) == 0
            session.commit()
        with agent_db.get_db_session() as session:
            assert session.query(CoinRequest).filter(CoinRequest.id == "p-z-old").first() is not None

    def test_env_knob_controls_window(self, coin_request_env, monkeypatch):
        monkeypatch.setenv("COIN_REQUEST_RETENTION_DAYS", "10")
        with agent_db.get_db_session() as session:
            self._row(session, "p-e-20d", CoinRequestStatus.EXPIRED, 20)
            self._row(session, "p-e-5d", CoinRequestStatus.EXPIRED, 5)
            session.commit()
            assert purge_terminal_coin_requests(session) == 1
            session.commit()
        with agent_db.get_db_session() as session:
            remaining = {r.id for r in session.query(CoinRequest).all()}
        assert remaining == {"p-e-5d"}
