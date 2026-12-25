"""#3401 pins: the published FOLLOWER_API_KEY opens /register + /execute to anyone.

Three bounds keep that from being a faucet drain or a free onboarding freeze:

* auto-approval requires ``wallet_address`` to match a *registered* agent's
  proven ``identity_address`` — arbitrary strings park at manual review;
* the rolling auto-grant budgets count only grants that paid (or are paying),
  so junk approved rows cannot squat them;
* ``/execute`` re-checks the budgets for ``approval_mode='automatic'`` rows —
  approval reserves nothing, payment is where the bound lives.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent_app import state
from agent_app.services import coin_request_policy
from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus

from .conftest import API_KEY, PAYOUT, FakeTransactionService, signed_transactions, stored_request

# Captured at import time — the conftest autouse stub replaces the module
# attribute per-test; this stays the real implementation for binding pins.
_REAL_IDENTITY_WALLETS = coin_request_policy._registered_identity_wallets

BOUND_WALLET = "0xe0383C465aF763F2489B61Ec169bB06E485DAB95"
UNBOUND_WALLET = "0x335de516468598827245e10094A9c014F4894a02"
GRANT = coin_request_policy.DEFAULT_AUTO_APPROVE_MAX
TX = "0x" + "ef" * 32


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


def _registry_with(*wallets: str):
    agents = {f"agent-{i}": SimpleNamespace(identity_address=w) for i, w in enumerate(wallets)}
    return SimpleNamespace(agents=agents)


def _use_real_binding(monkeypatch, registry) -> None:
    """Undo the conftest all-bound stub and install ``registry`` as the hub's."""
    monkeypatch.setattr(coin_request_policy, "_registered_identity_wallets", _REAL_IDENTITY_WALLETS)
    monkeypatch.setattr(state, "agent_registry", registry)


def _auto_row(session, request_id: str, *, paid: bool, amount: int = GRANT, approval_mode: str = "automatic") -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        CoinRequest(
            id=request_id,
            sender=f"sender-{request_id}",
            recipient="hub-coordinator",
            amount=amount,
            wallet_address=UNBOUND_WALLET,
            status=CoinRequestStatus.APPROVED,
            approval_mode=approval_mode,
            approved_by="coin-request-policy" if approval_mode == "automatic" else "cli",
            transaction_hash=TX if paid else None,
            created_at=now,
            expires_at=now + timedelta(hours=24),
        )
    )
    session.commit()


class TestWalletBinding:
    """Auto-approval is bound to a registered agent's proven wallet."""

    def test_unbound_wallet_parks_at_manual_review(self, session, monkeypatch):
        _use_real_binding(monkeypatch, _registry_with(BOUND_WALLET))
        status, reason = coin_request_policy.decide(session, "mallory", GRANT, UNBOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "not bound to a registered agent identity" in reason

    def test_bound_wallet_auto_approves(self, session, monkeypatch):
        _use_real_binding(monkeypatch, _registry_with(BOUND_WALLET))
        status, reason = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.APPROVED, reason

    def test_binding_is_case_insensitive_eip55(self, session, monkeypatch):
        _use_real_binding(monkeypatch, _registry_with(BOUND_WALLET.lower()))
        status, _ = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.APPROVED

    def test_registry_unavailable_fails_closed(self, session, monkeypatch):
        _use_real_binding(monkeypatch, None)
        status, reason = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "registry is unavailable" in reason

    def test_agent_without_identity_binding_does_not_count(self, session, monkeypatch):
        """Agents registered unsigned (identity_address=None) bind nothing."""
        registry = SimpleNamespace(agents={"anon": SimpleNamespace(identity_address=None)})
        _use_real_binding(monkeypatch, registry)
        status, _ = coin_request_policy.decide(session, "anon", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING


class TestCommittedRowsConsumeBudget:
    """#3401: junk approved rows must not squat the shared auto-grant budget."""

    def test_unpaid_approvals_count_while_open(self, session, monkeypatch):
        """#5170 INVERTS the #3401 accounting this class name still carries:
        approved-and-still-open rows count as committed money — otherwise a
        batch registered early and executed late drains the window it was
        never registered in. The junk-registration squatting #3401 feared is
        still bounded, by expiry: rows that never execute stop counting once
        their TTL lapses (pinned in test_coin_budget_window_5170 P5)."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        # Far more unpaid auto-approved value than the hourly budget — the
        # committed figure trips the admission gate.
        for i in range(10):
            _auto_row(session, f"junk-{i}", paid=False)
        status, reason = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason

    def test_paid_grants_still_trip_the_budget(self, session, monkeypatch):
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        _auto_row(session, "paid-1", paid=True)
        _auto_row(session, "paid-2", paid=True)
        status, reason = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason

    def test_in_flight_claims_count_as_committed(self, session, monkeypatch):
        """A ``claiming:`` marker is money on its way — it consumes budget."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "5")
        now = datetime.now(UTC).replace(tzinfo=None)
        session.add(
            CoinRequest(
                id="inflight-1",
                sender="sender-inflight",
                recipient="hub-coordinator",
                amount=GRANT,
                wallet_address=UNBOUND_WALLET,
                status=CoinRequestStatus.APPROVED,
                approval_mode="automatic",
                approved_by="coin-request-policy",
                transaction_hash="claiming:2026-01-01T00:00:00+00:00",
                created_at=now,
                expires_at=now + timedelta(hours=24),
            )
        )
        session.commit()
        status, reason = coin_request_policy.decide(session, "agent-0", GRANT, BOUND_WALLET, sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason


class TestExecuteBudgetGate:
    """The pay-time re-check: approval reserves nothing, payment is bounded."""

    @pytest.fixture
    def auto_client(self, bare_client, coin_request_env):
        from aitbc.db import agent_db as _db

        with _db.get_db_session() as session:
            now = datetime.now(UTC).replace(tzinfo=None)
            session.add(
                CoinRequest(
                    id="auto-req-1",
                    sender="agent-under-test",
                    recipient="hub-coordinator",
                    amount=PAYOUT,
                    wallet_address="0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281",
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="automatic",
                    approved_by="coin-request-policy",
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                )
            )
        return bare_client

    def _execute(self, client):
        return client.post(
            "/api/v1/agent/coin-requests/execute",
            json={"request_id": "auto-req-1"},
            headers={"x-api-key": API_KEY},
        )

    def test_over_budget_auto_grant_is_refused_unpaid(self, auto_client, monkeypatch):
        FakeTransactionService.instances.clear()
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "0.000001")
        response = self._execute(auto_client)
        assert response.status_code == 429
        assert "budget" in response.json()["detail"].lower()
        assert signed_transactions() == []
        # The row stays APPROVED and unpaid — it can pay when the window frees.
        stored = stored_request("auto-req-1")
        assert stored is not None and stored.transaction_hash is None

    def test_manual_row_bypasses_the_auto_budget(self, bare_client, coin_request_env, monkeypatch):
        FakeTransactionService.instances.clear()
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "0.000001")
        from aitbc.db import agent_db as _db

        with _db.get_db_session() as session:
            now = datetime.now(UTC).replace(tzinfo=None)
            session.add(
                CoinRequest(
                    id="manual-req-1",
                    sender="agent-under-test",
                    recipient="hub-coordinator",
                    amount=PAYOUT,
                    wallet_address="0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281",
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="manual",
                    approved_by="cli",
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                )
            )
        response = bare_client.post(
            "/api/v1/agent/coin-requests/execute",
            json={"request_id": "manual-req-1"},
            headers={"x-api-key": API_KEY},
        )
        assert response.status_code == 200
        assert len(signed_transactions()) == 1

    def test_auto_grant_within_budget_executes(self, auto_client):
        FakeTransactionService.instances.clear()
        response = self._execute(auto_client)
        assert response.status_code == 200
        assert len(signed_transactions()) == 1
