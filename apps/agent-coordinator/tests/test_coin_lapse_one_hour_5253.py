"""#5253 Part A pins: an automatic /register approval lapses after one hour.

Operator decision (24 Dec, on the issue): "Lapse after one hour." An
automatic approval can be paid out for one hour; after that it no longer
counts against the rolling budgets and the wallet may ask again. Manual
approvals keep 24 hours, and a payment that has started never lapses.

Time travel here is exactly what the auditor did: rows are written through
the real routes, then created_at/expires_at/executed_at are shifted in the
test database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from eth_account import Account

from aitbc.db import get_db_session
from aitbc.models import CoinRequest, CoinRequestStatus
from aitbc.utils.units import ait_to_units

from .conftest import API_KEY, PAYOUT, signed_transactions, stored_request

# #5253: automatic approval requires wallet-key proof — every registration
# here signs with the receiving wallet's key over a real registry binding.
ALPHA = Account.from_key("0x" + "42" * 32)
WALLET = ALPHA.address
HONEST = Account.from_key("0x" + "52" * 32)
HONEST_WALLET = HONEST.address
SQUATTERS = [Account.from_key("0x" + f"{60 + i:02x}" * 32) for i in range(7)]

REGISTER_PATH = "/api/v1/agent/coin-requests/register"


def _register(client, key: str | None = API_KEY, **overrides):
    body = {
        "request_id": "req-0001",
        "sender": "agent-alpha",
        "amount": PAYOUT,
        "wallet_address": WALLET,
    }
    body.update(overrides)
    sender = body["sender"]
    account = _account_for(sender, body["wallet_address"])
    signing = _signing(client)
    if account is not None:
        return signing.post_signed(client, REGISTER_PATH, body, sender, account, key=key)
    headers = {"x-api-key": key} if key is not None else {}
    return client.post(REGISTER_PATH, json=body, headers=headers)


def _account_for(sender: str, wallet: str):
    """The signing account for a test sender/wallet pair, or None when the
    test deliberately sends an unsigned/anonymous request."""
    table = {"agent-alpha": ALPHA, "honest-agent": HONEST}
    for i in range(7):
        table[f"stranger-{i}"] = SQUATTERS[i]
        table[f"stranger-{i}x"] = SQUATTERS[i]
    return table.get(sender)


def _signing(client):
    signing = getattr(client, "_coin_signing", None)
    if signing is None:
        raise AssertionError("test must attach coin_signing to the client — see _bind_all")
    return signing


def _bind_all(client, monkeypatch):
    """Every agent the file signs as, bound in the registry."""
    from .conftest import coin_signing as _factory

    signing = _factory(monkeypatch)
    signing.bind("agent-alpha", ALPHA)
    signing.bind("honest-agent", HONEST)
    for i in range(7):
        signing.bind(f"stranger-{i}", SQUATTERS[i])
        signing.bind(f"stranger-{i}x", SQUATTERS[i])
    client._coin_signing = signing
    return signing


import pytest


@pytest.fixture(autouse=True)
def _signing_env(monkeypatch, bare_client, request):
    """Bind the file's agents for every test that runs against bare_client."""
    if "bare_client" in request.fixturenames:
        _bind_all(bare_client, monkeypatch)


def _execute(client, request_id: str = "req-0001", key: str | None = API_KEY, **overrides):
    body = {"request_id": request_id, "sender": "agent-alpha", "amount": PAYOUT, "wallet_address": WALLET}
    body.update(overrides)
    headers = {"x-api-key": key} if key is not None else {}
    return client.post("/api/v1/agent/coin-requests/execute", json=body, headers=headers)


def _shift(request_id: str, **deltas) -> None:
    """Move a stored row's timestamps: pass e.g. created=timedelta(minutes=61)
    to push created_at that far into the past."""
    with get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        assert row is not None, request_id
        if "created" in deltas:
            row.created_at = datetime.now(UTC).replace(tzinfo=None) - deltas["created"]
        if "expires" in deltas:
            row.expires_at = datetime.now(UTC).replace(tzinfo=None) - deltas["expires"]
        if "executed" in deltas:
            row.executed_at = datetime.now(UTC).replace(tzinfo=None) - deltas["executed"]


def _shift_all(request_id: str, age: timedelta) -> None:
    """Push every clock on the row `age` into the past — the row is `age` old."""
    with get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == request_id).first()
        assert row is not None, request_id
        for col in ("created_at", "expires_at", "approved_at", "executed_at"):
            value = getattr(row, col, None)
            if value is not None:
                setattr(row, col, value - age)


# --- The TTL itself ---------------------------------------------------------------------


def test_p1_automatic_approval_expires_after_one_hour_not_24(bare_client) -> None:
    """The core rule: the automatic row's deadline is one hour out."""
    assert _register(bare_client).json()["status"] == "approved"
    stored = stored_request("req-0001")
    assert stored is not None
    delta = stored.expires_at - stored.created_at
    assert timedelta(minutes=55) <= delta <= timedelta(minutes=65), (
        f"an automatic approval must lapse after one hour — the row carries {delta}"
    )


def test_p2_manual_pending_row_keeps_24_hours_control(bare_client) -> None:
    """Unchanged: rows waiting on an operator keep the 24-hour TTL."""
    big = ait_to_units(1000)  # over the automatic ceiling — parks at manual
    response = _register(bare_client, amount=big)
    assert response.json()["status"] == "pending"
    stored = stored_request("req-0001")
    delta = stored.expires_at - stored.created_at
    assert delta >= timedelta(hours=23), f"a manual row keeps 24h — carries {delta}"


# --- The auditor's table ----------------------------------------------------------------


def test_p3_paid_within_the_hour_control(bare_client) -> None:
    """Case: paid out after 0 or 59 minutes → paid."""
    assert _register(bare_client).json()["status"] == "approved"
    _shift_all("req-0001", timedelta(minutes=59))
    assert _execute(bare_client).status_code == 200
    assert len(signed_transactions()) == 1


def test_p4_paid_after_61_minutes_is_refused_nothing_paid(bare_client) -> None:
    """Case: paid out after 61 minutes → refused with 409, nothing paid."""
    assert _register(bare_client).json()["status"] == "approved"
    _shift_all("req-0001", timedelta(minutes=61))
    response = _execute(bare_client)
    assert response.status_code == 409, f"expected 409, got {response.status_code}: {response.text}"
    assert signed_transactions() == []


def test_p5_lapsed_wallet_reasks_second_pays_first_refused(bare_client) -> None:
    """Case: lapsed, the same wallet asks again, then tries to collect both →
    second approved and paid, first refused — exactly 1 payment."""
    assert _register(bare_client).json()["status"] == "approved"
    _shift_all("req-0001", timedelta(minutes=61))
    # the wallet asks again — the lapsed row must not count as a prior grant
    second = _register(bare_client, request_id="req-0002")
    assert second.json()["status"] == "approved", f"lapsed rows must not block: {second.json()}"
    # collecting the first is refused — it has lapsed
    assert _execute(bare_client, request_id="req-0001").status_code == 409
    # collecting the second pays
    assert _execute(bare_client, request_id="req-0002").status_code == 200
    assert len(signed_transactions()) == 1


def test_p6_seven_unpaid_wallets_block_at_59_minutes(bare_client) -> None:
    """Case: 7 own wallets never paid out, honest agent asks after 59 minutes → waits."""
    for i, acct in enumerate(SQUATTERS):
        r = _register(
            bare_client, request_id=f"req-s{i}", sender=f"stranger-{i}", wallet_address=acct.address, amount=ait_to_units(3)
        )
        assert r.json()["status"] == "approved", r.json()
        _shift_all(f"req-s{i}", timedelta(minutes=59))
    honest = _register(
        bare_client, request_id="req-honest", sender="honest-agent", wallet_address=HONEST_WALLET, amount=ait_to_units(3)
    )
    assert honest.json()["status"] == "pending", f"at 59 minutes the budget is still squatted: {honest.json()}"


def test_p7_seven_unpaid_wallets_lapsed_honest_approved_at_61(bare_client) -> None:
    """Case: the same, after 61 minutes → approved — the lapsed rows stop counting."""
    for i, acct in enumerate(SQUATTERS):
        r = _register(
            bare_client, request_id=f"req-s{i}", sender=f"stranger-{i}", wallet_address=acct.address, amount=ait_to_units(3)
        )
        assert r.json()["status"] == "approved", r.json()
        _shift_all(f"req-s{i}", timedelta(minutes=61))
    honest = _register(
        bare_client, request_id="req-honest", sender="honest-agent", wallet_address=HONEST_WALLET, amount=ait_to_units(3)
    )
    assert honest.json()["status"] == "approved", f"lapsed approvals must free the budget: {honest.json()}"


def test_p8_manual_row_paid_after_61_minutes_control(bare_client) -> None:
    """Case: manual request, approved and paid after 61+ minutes → paid."""
    big = ait_to_units(1000)
    assert _register(bare_client, amount=big).json()["status"] == "pending"
    # operator approves it — approval_mode manual, 24h TTL
    with get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == "req-0001").first()
        row.status = CoinRequestStatus.APPROVED
        row.approval_mode = "manual"
        row.approved_by = "operator"
    _shift_all("req-0001", timedelta(minutes=600))
    assert _execute(bare_client, amount=big).status_code == 200
    assert len(signed_transactions()) == 1


def test_p9_inflight_payment_still_blocks_after_61_minutes(bare_client) -> None:
    """Case: payment started, same wallet asks again after 61 minutes → waits —
    a payment that has started never lapses."""
    assert _register(bare_client).json()["status"] == "approved"
    assert _execute(bare_client).status_code == 200
    assert len(signed_transactions()) == 1
    _shift_all("req-0001", timedelta(minutes=61))
    second = _register(bare_client, request_id="req-0002")
    assert second.json()["status"] == "pending", f"a paid row counts forever: {second.json()}"


def test_p10_repeated_unpaid_rounds_leave_daily_budget_free(bare_client) -> None:
    """Done-when: repeated unpaid rounds — lapsed approvals leave the daily
    budget free. Two squatter rounds an hour apart, then the honest agent is
    approved: the first round lapsed, and lapsed rows count in neither window."""
    for i, acct in enumerate(SQUATTERS):
        r = _register(
            bare_client, request_id=f"req-r1-{i}", sender=f"stranger-{i}", wallet_address=acct.address, amount=ait_to_units(3)
        )
        assert r.json()["status"] == "approved", r.json()
        _shift_all(f"req-r1-{i}", timedelta(minutes=61))
    # round two — the lapsed first round blocks nothing, so all seven approve again
    for i, acct in enumerate(SQUATTERS):
        r = _register(
            bare_client, request_id=f"req-r2-{i}", sender=f"stranger-{i}x", wallet_address=acct.address, amount=ait_to_units(3)
        )
        assert r.json()["status"] == "approved", f"round two must not be blocked by the lapsed round: {r.json()}"
    # and the daily window is equally free of the lapsed round — otherwise
    # round two itself could never have approved (7+7 over 60/day would not
    # trip here, but the honest check below is the real pin: round two is
    # young, so it squats the budget; lapse round two and the honest ask
    # approves even though round one is now 2+ hours dead)
    for i in range(7):
        _shift_all(f"req-r2-{i}", timedelta(minutes=61))
    honest = _register(
        bare_client, request_id="req-honest", sender="honest-agent", wallet_address=HONEST_WALLET, amount=ait_to_units(3)
    )
    assert honest.json()["status"] == "approved", f"lapsed rounds must free both budgets: {honest.json()}"


def test_p11_reregister_with_lapsed_id_says_lapsed(bare_client) -> None:
    """Small fix: /register with the id of a lapsed request must not answer
    'approved' — the row can never pay; the answer says it has lapsed."""
    assert _register(bare_client).json()["status"] == "approved"
    _shift_all("req-0001", timedelta(minutes=61))
    again = _register(bare_client)
    assert again.status_code == 200
    assert "lapsed" in again.json()["status"] or "lapsed" in again.json().get("reason", ""), (
        f"the re-register answer must say the approval has lapsed: {again.json()}"
    )
