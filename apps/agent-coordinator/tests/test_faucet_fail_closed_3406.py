"""#3406 — the coordinator faucet must fail closed on missing FAUCET_*.

``TransactionService`` falls back ``FAUCET_*`` → ``GENESIS_*`` so
treasury-keyed services keep working. The agent-coordinator's grant paths
(`/execute` and the WS coin grant) must NOT inherit that: a missing, empty
or misspelled ``FAUCET_*`` line would silently turn the capped 3 AIT grant
into a treasury-funded payout. Both paths now bind
``FaucetTransactionService``, which resolves ``FAUCET_*`` alone.

These pins re-patch the router's ``TransactionService`` global to the real
strict class (the suite fixture swaps in ``FakeTransactionService``) and
prove the GENESIS-only env — the exact hub misconfiguration from the
audit — answers 503 instead of signing.
"""

from __future__ import annotations

import pytest

from aitbc.crypto.transaction_service import FaucetTransactionService
from aitbc.db import agent_db
from aitbc.models import CoinRequestStatus
from agent_app.routers import coin_requests

from .conftest import API_KEY, PAYOUT, store_request

APPROVED = {"id": "req-faucet-1", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}

FAUCET_PK = "ab" * 32
FAUCET_ADDR = "0x" + "22" * 20
GENESIS_PK = "11" * 32
GENESIS_ADDR = "0x" + "33" * 20


@pytest.fixture
def strict_client(bare_client):
    """A hub whose signer is the real FAUCET_*-only class, with one approved row."""
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    return bare_client


def _use_strict_signer(monkeypatch) -> None:
    monkeypatch.setattr(coin_requests, "TransactionService", FaucetTransactionService)


def _execute(client) -> object:
    return client.post(
        "/api/v1/agent/coin-requests/execute",
        json={
            "request_id": APPROVED["id"],
            "sender": "agent-under-test",
            "amount": APPROVED["amount"],
            "wallet_address": APPROVED["wallet_address"],
            "approved_by": "cli",
        },
        headers={"x-api-key": API_KEY},
    )


def _env(monkeypatch, *, faucet_key=None, faucet_addr=None, genesis_key=None, genesis_addr=None) -> None:
    for name, value in (
        ("FAUCET_PRIVATE_KEY", faucet_key),
        ("FAUCET_ADDRESS", faucet_addr),
        ("GENESIS_PRIVATE_KEY", genesis_key),
        ("GENESIS_ADDRESS", genesis_addr),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def test_router_binds_faucet_only_signer() -> None:
    """The /execute module global is the strict class — not the base fallback."""
    assert coin_requests.TransactionService is FaucetTransactionService


def test_ws_stream_binds_faucet_only_signer() -> None:
    """The WS grant path resolves the same strict class via agent_stream."""
    from agent_app.websocket import agent_stream

    assert agent_stream.TransactionService is FaucetTransactionService


def test_execute_refuses_genesis_only_env(strict_client, monkeypatch) -> None:
    """The audit repro: GENESIS_* present, FAUCET_* absent → 503, no signing."""
    _use_strict_signer(monkeypatch)
    _env(monkeypatch, genesis_key=GENESIS_PK, genesis_addr=GENESIS_ADDR)

    resp = _execute(strict_client)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "FAUCET_PRIVATE_KEY not configured on this node"


def test_execute_refuses_blank_faucet_key(strict_client, monkeypatch) -> None:
    """An empty FAUCET_PRIVATE_KEY counts as missing even with GENESIS_* set."""
    _use_strict_signer(monkeypatch)
    _env(
        monkeypatch,
        faucet_key="",
        faucet_addr=FAUCET_ADDR,
        genesis_key=GENESIS_PK,
        genesis_addr=GENESIS_ADDR,
    )

    resp = _execute(strict_client)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "FAUCET_PRIVATE_KEY not configured on this node"


def test_execute_refuses_missing_faucet_address(strict_client, monkeypatch) -> None:
    """FAUCET key without FAUCET_ADDRESS fails closed on the address gate."""
    _use_strict_signer(monkeypatch)
    _env(
        monkeypatch,
        faucet_key=FAUCET_PK,
        genesis_key=GENESIS_PK,
        genesis_addr=GENESIS_ADDR,
    )

    resp = _execute(strict_client)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "FAUCET_ADDRESS not configured on this node"
