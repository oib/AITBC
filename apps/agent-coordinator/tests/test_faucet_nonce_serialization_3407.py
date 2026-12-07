"""#3407 pins: faucet nonce collisions between /execute and the WS grant.

Two defects shared one root — both payout paths sign on the same faucet
account:

- ``/execute`` signed with ``TRANSACTION_FEE = 10`` (10 base units) while
  the WS grant and the CLI pay ``DEFAULT_TX_FEE_UNITS`` (0.01 AIT). A WS
  grant signed while an /execute payout was pending replaced it in the
  mempool, and the coin-request row kept the dropped hash as paid.
- Both paths read the *sealed* account nonce, so back-to-back payouts
  signed the same nonce even with equal fees. ``FaucetTransactionService
  .get_nonce`` is now pending-aware (node ``nonce_view`` mempool) and a
  process-wide ``FAUCET_SIGNER_LOCK`` serialises sign→submit across both
  callers.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from aitbc.crypto import transaction_service as txsvc  # noqa: E402
from aitbc.crypto.transaction_service import FaucetTransactionService, TransactionService  # noqa: E402


def _signer_lock():
    """The shared faucet lock, or None on unfixed source — pins must fail
    behaviorally, not at import/collection time."""
    return getattr(txsvc, "FAUCET_SIGNER_LOCK", None)


from aitbc.utils.units import DEFAULT_TX_FEE_UNITS  # noqa: E402

from agent_app.routers import coin_requests  # noqa: E402
from agent_app.websocket import agent_stream, agent_stream_coins  # noqa: E402

from .conftest import API_KEY, PAYOUT, signed_transactions, store_request  # noqa: E402
from aitbc.models import CoinRequestStatus  # noqa: E402

APPROVED = {"id": "req-3407", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}


# --- Canonical fee -----------------------------------------------------------------


def test_execute_signs_canonical_default_fee(bare_client, coin_request_env):
    """The headline pin: /execute must pay the same 0.01 AIT fee the WS
    grant pays — a 10-unit fee is what let the WS tx evict it."""
    from aitbc.db import agent_db

    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)

    response = bare_client.post(
        "/api/v1/agent/coin-requests/execute",
        json={
            "request_id": APPROVED["id"],
            "sender": "agent-under-test",
            "amount": PAYOUT,
            "wallet_address": APPROVED["wallet_address"],
            "approved_by": "cli",
        },
        headers={"x-api-key": API_KEY},
    )

    assert response.status_code == 200
    signed = signed_transactions()
    assert len(signed) == 1
    assert signed[0]["fee"] == DEFAULT_TX_FEE_UNITS


def test_execute_fee_constant_is_the_canonical_default():
    """Guard-shaped pin: the constant itself must track the shared default,
    not a stale literal."""
    assert coin_requests.TRANSACTION_FEE == DEFAULT_TX_FEE_UNITS
    assert DEFAULT_TX_FEE_UNITS == 360_000  # 0.01 AIT in base units


# --- Pending-aware nonce ------------------------------------------------------------


class _MempoolClient:
    """Stands in for AITBCHTTPClient inside FaucetTransactionService.get_nonce."""

    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    def get(self, endpoint, params=None, headers=None):
        self.calls.append((endpoint, params))
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _service_with_nonce(monkeypatch, sealed: int, mempool_payload) -> tuple[FaucetTransactionService, _MempoolClient]:
    monkeypatch.setenv("FAUCET_PRIVATE_KEY", "0x" + "22" * 32)
    monkeypatch.setenv("FAUCET_ADDRESS", "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43")
    monkeypatch.setattr(TransactionService, "get_nonce", lambda self, address: sealed)
    client = _MempoolClient(mempool_payload)
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", lambda *a, **kw: client)
    return FaucetTransactionService(), client


def _mempool_view(*entries: dict, complete: bool = True) -> dict:
    return {
        "success": True,
        "nonce_view_complete": complete,
        "transactions": list(entries),
        "count": len(entries),
    }


def test_nonce_extends_past_pending_faucet_txs(monkeypatch):
    """Sealed nonce 5 with pending nonces 5 and 7 → next free is 8. Unfixed,
    the inherited get_nonce returns the sealed 5 and the new tx collides."""
    svc, _ = _service_with_nonce(
        monkeypatch,
        5,
        _mempool_view(
            {"from": "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43", "nonce": 5, "to": "0xabc", "amount": 1},
            {"from": "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43", "nonce": 7, "to": "0xdef", "amount": 2},
            {"from": "0xOTHER", "nonce": 99, "to": "0xabc", "amount": 1},
        ),
    )
    assert svc.get_nonce("0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43") == 8


def test_nonce_ignores_other_senders(monkeypatch):
    """Guard: pending txs from other accounts must not move our nonce."""
    svc, _ = _service_with_nonce(
        monkeypatch,
        5,
        _mempool_view({"from": "0xOTHER", "nonce": 42, "to": "0xabc", "amount": 1}),
    )
    assert svc.get_nonce("0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43") == 5


def test_nonce_degrades_to_sealed_on_incomplete_view(monkeypatch):
    """Guard: nonce_view_complete=False means 'cannot classify' — never
    advertise a slot the chain may still hold; fall back to sealed."""
    svc, _ = _service_with_nonce(
        monkeypatch,
        5,
        _mempool_view({"from": "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43", "nonce": 7}, complete=False),
    )
    assert svc.get_nonce("0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43") == 5


def test_nonce_degrades_to_sealed_on_probe_failure(monkeypatch):
    """Guard: a mempool probe error must not block signing."""
    svc, _ = _service_with_nonce(monkeypatch, 5, RuntimeError("rpc down"))
    assert svc.get_nonce("0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43") == 5


# --- Shared signer lock ---------------------------------------------------------------


def test_both_payout_paths_share_one_signer_lock():
    """The lock only serialises if both callers hold the SAME object."""
    lock = _signer_lock()
    assert lock is not None, "FAUCET_SIGNER_LOCK missing — payout paths are unserialised"
    assert getattr(coin_requests, "FAUCET_SIGNER_LOCK", None) is lock
    assert getattr(agent_stream_coins, "FAUCET_SIGNER_LOCK", None) is lock


def test_ws_sign_submit_blocks_while_lock_held(coin_request_env, monkeypatch):
    """Behavioural: with the shared lock held, the WS grant cannot reach the
    signer — the /execute path owns the nonce window until it submits."""
    fake_tx = MagicMock()
    fake_tx.generate_signed_transaction = MagicMock(return_value={"nonce": 9, "signed": True})
    monkeypatch.setattr(agent_stream, "TransactionService", lambda: fake_tx)
    monkeypatch.setattr(
        agent_stream, "_submit_transaction", lambda tx: {"success": True, "transaction_hash": "0xabc", "_outcome": "ok"}
    )

    done = threading.Event()
    outcome = {}

    def _run():
        outcome["result"] = agent_stream_coins._sign_submit_claim(
            "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43", PAYOUT, "claim-3407"
        )
        done.set()

    lock = _signer_lock()
    assert lock is not None, "FAUCET_SIGNER_LOCK missing — payout paths are unserialised"
    with lock:
        t = threading.Thread(target=_run)
        t.start()
        time.sleep(0.3)
        assert not done.is_set(), "WS grant signed while /execute held the faucet lock"
        assert fake_tx.generate_signed_transaction.call_count == 0
    t.join(timeout=10)
    assert done.is_set()
    assert fake_tx.generate_signed_transaction.call_count == 1


def test_nonce_probe_hits_rpc_mempool_path(monkeypatch):
    """#4425: the nonce_view probe must call /rpc/mempool — the bare
    /mempool path 404s on the node and silently degrades every grant to
    the sealed nonce."""
    svc, client = _service_with_nonce(
        monkeypatch,
        5,
        _mempool_view({"from": "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43", "nonce": 5}),
    )
    svc.get_nonce("0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43")
    endpoints = [endpoint for endpoint, _params in client.calls]
    assert "/rpc/mempool" in endpoints
    assert "/mempool" not in [e for e in endpoints if e != "/rpc/mempool"]


def test_nonce_probe_scopes_nonce_view_to_sender(monkeypatch):
    """#4462: the nonce_view probe must pass ``sender=<address>`` — the node
    judges completeness over that sender's pending set (#4446), so a
    chain-wide backlog above the page cap cannot degrade every faucet
    grant to the sealed nonce. Older nodes ignore the param."""
    addr = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"
    svc, client = _service_with_nonce(
        monkeypatch,
        5,
        _mempool_view({"from": addr, "nonce": 5, "to": "0xabc", "amount": 1}),
    )
    svc.get_nonce(addr)
    mempool_calls = [params for endpoint, params in client.calls if endpoint == "/rpc/mempool"]
    assert mempool_calls, "expected a /rpc/mempool probe"
    assert all(params.get("sender") == addr for params in mempool_calls)
