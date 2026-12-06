"""#4251 pins — claim recovery address matching is case-insensitive.

Ported from tests/unit/test_coin_request_recovery.py, whose source-slice
loader broke when #3408 deleted ``_compute_attempt_hash``. The rest of that
file's coverage is already pinned by test_coin_claim_race_3400 /
test_coin_rejected_tx_3405 against the real module; what was still unique
is the canonical-address leg: the sealed ``/rpc/transactions`` query is
case-insensitive, so a lower-case row must still match a checksummed
sender/recipient — else the nonce match misses and a live claim releases
into a second payment.
"""

from __future__ import annotations

import pytest

from aitbc.db import agent_db
from aitbc.models import CoinRequestStatus

from agent_app.routers import coin_requests

from .conftest import FakeTransactionService, PAYOUT, store_request, stored_request
from .test_coin_claim_race_3400 import APPROVED, GENESIS, _claim, _seed_claimed
from .test_coin_rejected_tx_3405 import _patch_chain, _sealed_row


@pytest.fixture
def claimed_env(bare_client, monkeypatch):
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    return bare_client


def test_lowercase_sealed_recipient_still_finalizes(claimed_env, monkeypatch):
    """A lower-case sealed recipient must match the checksummed wallet on
    the request — the case-insensitive query can return either form."""
    claim = _claim(age_seconds=10)
    _seed_claimed(claim)
    row = _sealed_row(recipient=APPROVED["wallet_address"].lower())
    _patch_chain(monkeypatch, [row])
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found == row["tx_hash"]
    assert stored_request(APPROVED["id"]).transaction_hash == row["tx_hash"]


def test_lowercase_sealed_sender_still_finalizes(claimed_env, monkeypatch):
    """Same for the sender leg: a lower-case sealed sender must match the
    checksummed genesis address."""
    claim = _claim(age_seconds=10)
    _seed_claimed(claim)
    row = _sealed_row(sender=GENESIS.lower())
    _patch_chain(monkeypatch, [row])
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found == row["tx_hash"]
    assert stored_request(APPROVED["id"]).transaction_hash == row["tx_hash"]


def test_wrong_recipient_sealed_row_does_not_finalize(claimed_env, monkeypatch):
    """Nonce+sender+amount match but a different recipient is NOT our payout —
    a live claim is kept (never finalized to the foreign tx, never released
    into a second payment)."""
    claim = _claim(age_seconds=10)
    _seed_claimed(claim)
    row = _sealed_row(recipient="0x" + "11" * 20)
    _patch_chain(monkeypatch, [row])
    found = coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"])
    assert found is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim
