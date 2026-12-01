"""#3405 pins — claim recovery must not adopt a rejected/unlanded tx.

``/execute`` claim recovery scanned ``/rpc/transactions`` history rows on
nonce+sender+recipient+amount alone. A proposer-recorded rejection keeps
its row forever with ``status='rejected'`` and ``block_height=NULL`` —
the nonce leg matched, the request finalized APPROVED/paid, and the
recipient was never paid. The scan now accepts only sealed
(``block_height`` set), non-rejected history rows; mempool-shaped entries
carry neither field and are unaffected.
"""

from __future__ import annotations


import pytest

from aitbc.db import agent_db
from aitbc.models import CoinRequestStatus

from agent_app.routers import coin_requests

from .conftest import FakeTransactionService, PAYOUT, store_request, stored_request
from .test_coin_claim_race_3400 import APPROVED, GENESIS, NONCE, _claim, _seed_claimed


def _sealed_row(**overrides) -> dict:
    """A real /rpc/transactions history row shape (see _tx_result_row)."""
    row = {
        "transaction_id": 42,
        "tx_hash": "0x" + "cd" * 32,
        "block_height": 1234,
        "sender": GENESIS,
        "recipient": APPROVED["wallet_address"],
        "payload": {},
        "type": "TRANSFER",
        "status": "sealed",
        "nonce": NONCE,
        "value": PAYOUT,
        "fee": 10,
    }
    row.update(overrides)
    return row


class _ChainClient:
    """Mempool empty; /rpc/transactions returns the given rows."""

    def __init__(self, rows):
        self._rows = rows

    def get_json(self, path, params=None):
        if path == "/rpc/mempool":
            return {"transactions": []}
        return list(self._rows)


def _patch_chain(monkeypatch, rows):
    class _Client(_ChainClient):
        def __init__(self, *_a, **_k):
            super().__init__(rows)

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _Client, raising=False)


# --- the predicate itself -----------------------------------------------------


def test_rejected_unlanded_row_is_not_our_payout():
    row = _sealed_row(status="rejected", block_height=None)
    assert coin_requests._entry_is_our_payout(row, row, PAYOUT) is False


def test_unlanded_pending_row_is_not_our_payout():
    row = _sealed_row(status="pending", block_height=None)
    assert coin_requests._entry_is_our_payout(row, row, PAYOUT) is False


def test_sealed_row_is_our_payout():
    row = _sealed_row(status="sealed", block_height=1234)
    assert coin_requests._entry_is_our_payout(row, row, PAYOUT) is True


def test_rejected_status_wins_even_with_block_height():
    row = _sealed_row(status="rejected", block_height=1234)
    assert coin_requests._entry_is_our_payout(row, row, PAYOUT) is False


def test_mempool_shaped_entry_unaffected():
    """Flat tx-body entries carry no status/block_height — still evaluated
    on type+amount alone."""
    entry = {"from": GENESIS, "to": APPROVED["wallet_address"], "amount": PAYOUT, "nonce": NONCE, "type": "TRANSFER"}
    assert coin_requests._entry_is_our_payout(entry, entry, PAYOUT) is True


# --- recovery end to end -------------------------------------------------------


@pytest.fixture
def claimed_env(bare_client, monkeypatch):
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    return bare_client


def test_rejected_tx_does_not_finalize_paid(claimed_env, monkeypatch):
    """The reported bug: a stale claim whose only chain trace is a rejected
    row must be RELEASED so the request can be retried — not adopted as paid."""
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)
    _seed_claimed(claim)
    _patch_chain(monkeypatch, [_sealed_row(status="rejected", block_height=None)])
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found is None
    assert stored_request(APPROVED["id"]).transaction_hash is None


def test_sealed_tx_still_finalizes(claimed_env, monkeypatch):
    """Regression guard: a genuinely sealed matching row is still adopted."""
    claim = _claim(age_seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)
    _seed_claimed(claim)
    row = _sealed_row(status="sealed", block_height=1234)
    _patch_chain(monkeypatch, [row])
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found == row["tx_hash"]
    assert stored_request(APPROVED["id"]).transaction_hash == row["tx_hash"]
