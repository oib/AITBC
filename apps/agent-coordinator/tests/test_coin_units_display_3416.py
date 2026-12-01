"""#3416 pins: coin-path operator/user-facing strings show AIT, never raw
compute-units, and name the faucet (not genesis).

Before this fix ``/execute`` logged base units labelled ``AIT`` (36,000,000x
off), the policy's ceiling reason and the WS ceiling error showed raw units,
and an empty faucet answered 400 "Insufficient genesis balance" with raw
unit counts — a server-side condition dressed as a client error.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

from .conftest import API_KEY, PAYOUT, FakeTransactionService, store_request

from agent_app.routers import coin_requests  # noqa: E402
from agent_app.services import coin_request_policy  # noqa: E402
from agent_app.websocket import agent_stream  # noqa: E402

from aitbc.db import agent_db  # noqa: E402
from aitbc.models import CoinRequestStatus  # noqa: E402
from aitbc.utils.units import ait_to_units  # noqa: E402

WALLET = "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"


def test_execute_empty_faucet_is_503_with_ait_amounts(bare_client, coin_request_env, monkeypatch) -> None:
    spec = {"id": "req-units-1", "amount": PAYOUT, "wallet_address": WALLET}
    with agent_db.get_db_session() as session:
        store_request(session, spec, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(FakeTransactionService, "get_balance", lambda _self, _address: PAYOUT - 1)

    response = bare_client.post(
        "/api/v1/agent/coin-requests/execute",
        json={
            "request_id": spec["id"],
            "sender": "agent-under-test",
            "amount": PAYOUT,
            "wallet_address": WALLET,
        },
        headers={"x-api-key": API_KEY},
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "faucet" in detail.lower()
    assert "AIT" in detail
    # Raw unit counts must not leak into the operator-facing string.
    assert str(PAYOUT - 1) not in detail
    assert str(PAYOUT + coin_requests.TRANSACTION_FEE) not in detail


def test_policy_ceiling_reason_shows_ait_not_units(coin_request_env, monkeypatch) -> None:
    monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "1")
    with agent_db.get_db_session() as session:
        status, reason = coin_request_policy.decide(session, "agent-x", ait_to_units(2), WALLET)
    assert status is CoinRequestStatus.PENDING
    assert "2 AIT" in reason
    assert "1 AIT" in reason
    assert str(ait_to_units(2)) not in reason


def test_ws_ceiling_error_shows_ait_not_units(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "coins.db"))
    monkeypatch.setenv("COIN_REQUEST_AUTO_APPROVE_MAX", "1")

    result = asyncio.run(
        agent_stream.request_coins_handler(
            {
                "sender_id": "agent-y",
                "content": json.dumps({"amount": ait_to_units(2), "wallet_address": WALLET}),
            },
            agent_stream.ConnectionManager(),
            MagicMock(),
        )
    )

    assert result["action"] == "coin_request_failed"
    assert "1 AIT" in result["error"]
    assert str(ait_to_units(2)) not in result["error"]
