"""#5170 pins — the rolling auto-grant budget windows count registration time,
not payment time: rows registered early and executed late fall out of the
window before they are paid, and expired paid rows drop out entirely, so the
hourly/daily caps can be exceeded.

Post-fix contract:
- a payment counts in the window containing its PAYMENT time (``executed_at``,
  falling back to ``created_at`` for rows paid before the column existed)
- an approved, still-open, unpaid row counts as committed money
- expiry does not lift a payment out of the window
- the pay-time gate does not double-count the row being paid
- each grant also counts the transaction fee the faucet spends on it
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent_app.services import coin_request_policy
from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS

GRANT = coin_request_policy.DEFAULT_AUTO_APPROVE_MAX


def _wallet(n: int) -> str:
    return f"0x{n:040x}"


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
    *,
    created: datetime,
    amount: int = GRANT,
    paid: bool = True,
    executed_at: datetime | None | object = "unset",
    ttl_hours: float = 24,
) -> None:
    """Seed an automatic approved row. ``executed_at`` is written only when the
    model carries the column — pre-fix the closest expressible state is
    'paid, created aged', which IS the defect: there is no way to say
    'paid now'."""
    kwargs = {}
    if executed_at != "unset":
        probe = CoinRequest.__table__.columns.keys() if hasattr(CoinRequest, "__table__") else []
        if "executed_at" in probe:
            kwargs["executed_at"] = executed_at
    session.add(
        CoinRequest(
            id=request_id,
            sender=f"sender-{request_id}",
            recipient="hub-coordinator",
            amount=amount,
            wallet_address=_wallet(abs(hash(request_id)) % 10**10 + 100),
            status=CoinRequestStatus.APPROVED,
            approval_mode="automatic",
            approved_by="coin-request-policy",
            transaction_hash="0x" + "ab" * 32 if paid else None,
            created_at=created,
            expires_at=created + timedelta(hours=ttl_hours),
            **kwargs,
        )
    )
    session.commit()


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TestPaymentTimeWindow:
    def test_p1_expired_but_recently_paid_counts_in_window(self, session, monkeypatch):
        """Created 30 min ago, paid in that window, TTL 31 min — now expired.
        The payment is inside the rolling hour by any measure and must count;
        pre-fix the expiry clause drops it from the window entirely."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        created = _now() - timedelta(minutes=30)
        _row(session, "p1-a", created=created, ttl_hours=0)  # already expired
        _row(session, "p1-b", created=created, ttl_hours=0)
        status, reason = coin_request_policy.decide(session, "sender-p1", GRANT, _wallet(1), sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason

    def test_p2_approved_open_unpaid_counts_as_committed(self, session, monkeypatch):
        """The auditor's literal ask: what is approved and still open counts.
        Two unpaid unexpired approvals fill the 6-unit hour budget; pre-fix
        unpaid rows count nothing at all."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        _row(session, "p2-a", created=_now(), paid=False)
        _row(session, "p2-b", created=_now(), paid=False)
        status, reason = coin_request_policy.decide(session, "sender-p2", GRANT, _wallet(2), sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason

    def test_p3_aged_rows_paid_now_count_now(self, session, monkeypatch):
        """The auditor matrix core: rows created 61 minutes ago but PAID now
        must count in the current hour window. Seeded as the post-payment
        state a real execution writes (executed_at=now); pre-fix has no way
        to express payment time at all — the closest state demonstrates the
        drain."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        created = _now() - timedelta(minutes=61)
        _row(session, "p3-a", created=created, executed_at=_now())
        _row(session, "p3-b", created=created, executed_at=_now())
        status, reason = coin_request_policy.decide(session, "sender-p3", GRANT, _wallet(3), sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason

    def test_p4_payment_ages_out_of_window_by_payment_time(self, session, monkeypatch):
        """Directional control: a payment made 2 hours ago frees the hourly
        budget even when the row is young-looking otherwise."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        created = _now() - timedelta(hours=3)
        paid_at = _now() - timedelta(hours=2)
        _row(session, "p4-a", created=created, executed_at=paid_at)
        _row(session, "p4-b", created=created, executed_at=paid_at)
        status, _ = coin_request_policy.decide(session, "sender-p4", GRANT, _wallet(4), sender_proven=1)
        assert status is CoinRequestStatus.APPROVED

    def test_p5_expired_unpaid_frees_budget(self, session, monkeypatch):
        """Control: an approved row that expired unpaid can never be spent —
        it must not squat the window (#1579 semantics preserved)."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        created = _now() - timedelta(minutes=30)
        _row(session, "p5-a", created=created, paid=False, ttl_hours=0)
        _row(session, "p5-b", created=created, paid=False, ttl_hours=0)
        status, _ = coin_request_policy.decide(session, "sender-p5", GRANT, _wallet(5), sender_proven=1)
        assert status is CoinRequestStatus.APPROVED

    def test_p6_paytime_gate_counts_payments_not_open_rows(self, session, monkeypatch):
        """The pay-time gate bounds money in motion, not commitments: open
        unpaid rows do not count here (they have cost nothing yet, and
        counting them would deadlock over-committed states). Admission is
        where commitments are bounded — P2 pins that side."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "3")
        _row(session, "p6-open", created=_now(), paid=False)
        ok, _ = coin_request_policy.auto_execute_budget_allows(session, GRANT)
        assert ok, "an open unpaid row must not block the pay-time gate"

    def test_p7_paytime_gate_refuses_when_payments_fill_window(self, session, monkeypatch):
        """The pay-time enforcement itself: a payment made now counts now —
        the second payment of a pair that only fits once must be refused.
        Pre-fix the paid row was created 61 minutes ago, so the window
        reads zero and the drain passes."""
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6")
        created = _now() - timedelta(minutes=61)
        _row(session, "p7-paid", created=created, executed_at=_now())
        ok, reason = coin_request_policy.auto_execute_budget_allows(session, GRANT)
        assert not ok
        assert "hourly" in reason

    def test_p8_fee_counts_per_grant(self, session, monkeypatch):
        """The auditor's small extra: each grant also spends the transaction
        fee. The window is tuned so the amounts alone leave exactly enough
        room for the probe — only the per-grant fees can push it over:
        two 3-AIT grants cost the faucet 6 + 2 x 0.01 = 6.02; budget 6.5;
        probe 0.49 fits without the fees (6.49 <= 6.5) but not with them
        (6.51 > 6.5)."""
        from aitbc.utils.units import ait_to_units

        assert DEFAULT_TX_FEE_UNITS > 0
        assert ait_to_units(3) == GRANT, "pin arithmetic assumes the 3-AIT default grant"
        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "6.5")
        monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "3")
        _row(session, "p8-a", created=_now())
        _row(session, "p8-b", created=_now())
        probe_amount = ait_to_units(0.49)
        status, reason = coin_request_policy.decide(session, "sender-p8", probe_amount, _wallet(8), sender_proven=1)
        assert status is CoinRequestStatus.PENDING
        assert "hourly" in reason


class TestExecuteWriteCoverage:
    def test_p9_real_execution_writes_payment_time_and_counts_now(self, coin_request_env, monkeypatch):
        """End-to-end: an AGED approved row executed through the real
        /execute endpoint must leave the payment counted in the current
        window — the auditor's exact drain. Seeds a row created 61 minutes
        ago, executes it for real, then probes the hour window: post-fix
        the payment counts (executed_at written at the claim); pre-fix —
        and under a mutant that drops the write — nothing counts."""
        from agent_app.routers import coin_requests
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from .conftest import API_KEY, PAYOUT

        monkeypatch.setenv("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", "0.1")
        created = _now() - timedelta(minutes=61)
        with agent_db.get_db_session() as session:
            session.add(
                CoinRequest(
                    id="p9-aged",
                    sender="agent-p9",
                    recipient="hub-coordinator",
                    amount=PAYOUT,
                    wallet_address=_wallet(9),
                    status=CoinRequestStatus.APPROVED,
                    approval_mode="automatic",
                    approved_by="coin-request-policy",
                    approved_at=created,
                    created_at=created,
                    expires_at=created + timedelta(hours=24),
                )
            )
            session.commit()

        app = FastAPI()
        app.include_router(coin_requests.router)
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/v1/agent/coin-requests/execute",
            json={
                "request_id": "p9-aged",
                "sender": "agent-p9",
                "amount": PAYOUT,
                "wallet_address": _wallet(9),
                "approved_by": "cli",
            },
            headers={"x-api-key": API_KEY},
        )
        assert resp.status_code == 200, resp.text

        with agent_db.get_db_session() as session:
            row = session.query(CoinRequest).filter(CoinRequest.id == "p9-aged").one()
            assert row.executed_at is not None, "the claim must write the payment time"
            assert (_now() - row.executed_at) < timedelta(minutes=2)
            # and the payment counts in the CURRENT hour window, despite
            # the row being registered 61 minutes ago
            probe = coin_request_policy._auto_granted_since(session, _now() - timedelta(hours=1))
            assert probe >= PAYOUT, "the aged-row payment must count by payment time"
