"""#4426 pins — the claim scan must not read a truncated mempool window as complete.

``scan_claimed_attempt_on_chain`` read ``/rpc/mempool?limit=500`` — a
fee-sorted top-N window — as if it were the whole pool. In a busy mempool
a still-pending faucet payout sorts past the cut, the scan reported
"absent", the stale claim was released and the request paid twice (the
#4389 recovery path, incomplete).

Fixes pinned here:

- the mempool query is sender-scoped (``sender=<payout address>``) so the
  limit slice applies after filtering (#4216 server-side support);
- a FULL window (``len >= limit``) with no match returns ``"keep"`` —
  absence cannot be proven — instead of falling through to release;
- a full window that DOES contain the match still recovers the hash;
- a partial window with no match still falls through to the sealed scan.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from aitbc.coin_request_claims import _MEMPOOL_SCAN_LIMIT, scan_claimed_attempt_on_chain
from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from agent_app.routers import coin_requests

from .conftest import (
    PAYOUT,
    FakeTransactionService,
    store_request,
    stored_request,
)

APPROVED = {"id": "req-4426", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}
GENESIS = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"  # FakeTransactionService.genesis_address
NONCE = 7


def _entry(nonce: int = NONCE, **overrides) -> dict:
    """A real /rpc/mempool entry: flat admitted tx body, no tx_hash."""
    entry = {
        "from": GENESIS,
        "to": APPROVED["wallet_address"],
        "amount": PAYOUT,
        "fee": 10,
        "nonce": nonce,
        "type": "TRANSFER",
        "signature": "0xsig",
        "chain_id": "test-chain",
    }
    entry.update(overrides)
    return entry


@pytest.fixture
def scripted_client(monkeypatch):
    """Queue-driven AITBCHTTPClient replacement for scan_claimed_attempt_on_chain."""
    state: dict = {"mempool": [], "sealed": [], "client": None}

    class _Queued:
        def __init__(self, *_a, **_k) -> None:
            self.calls: list[tuple[str, dict | None]] = []
            state["client"] = self

        def get_json(self, path, params=None):
            self.calls.append((path, params))
            if path == "/rpc/mempool":
                entries = state["mempool"]
                return {"success": True, "transactions": entries, "count": len(entries)}
            if path == "/rpc/transactions":
                return state["sealed"]
            return {"transactions": []}

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _Queued, raising=False)
    return state


def _tx_service() -> SimpleNamespace:
    return SimpleNamespace(genesis_address=GENESIS, rpc_url="http://rpc.test")


def _scan() -> str | None:
    return scan_claimed_attempt_on_chain(APPROVED["id"], NONCE, PAYOUT, APPROVED["wallet_address"], tx_service=_tx_service())


def test_scan_sends_sender_scoped_mempool_query(scripted_client) -> None:
    assert _scan() is None
    mempool_calls = [c for c in scripted_client["client"].calls if c[0] == "/rpc/mempool"]
    assert mempool_calls, "expected a /rpc/mempool call"
    params = mempool_calls[0][1] or {}
    assert params.get("sender") == GENESIS
    assert params.get("limit") == _MEMPOOL_SCAN_LIMIT


def test_full_window_without_match_keeps_claim(scripted_client) -> None:
    """500 foreign entries fill the window — absence is unprovable, so the
    scan must say 'keep' and never consult the sealed list."""
    scripted_client["mempool"] = [_entry(nonce=9000 + i) for i in range(_MEMPOOL_SCAN_LIMIT)]

    assert _scan() == "keep"
    paths = [p for p, _ in scripted_client["client"].calls]
    assert "/rpc/transactions" not in paths


def test_full_window_with_match_still_recovers(scripted_client) -> None:
    """A match inside a full window still wins — the window check only
    applies when nothing matched."""
    scripted_client["mempool"] = [_entry(nonce=9000 + i) for i in range(_MEMPOOL_SCAN_LIMIT - 1)] + [_entry()]

    found = _scan()
    assert found is not None and found != "keep"
    assert found.startswith("0x")


def test_partial_window_absent_falls_through_to_sealed(scripted_client) -> None:
    scripted_client["mempool"] = [_entry(nonce=9000 + i) for i in range(3)]
    scripted_client["sealed"] = []

    assert _scan() is None
    paths = [p for p, _ in scripted_client["client"].calls]
    assert "/rpc/transactions" in paths


# --- recovery-level: a full window must keep the row's claim -----------------


def _stale_claim() -> str:
    stamped = (datetime.now(UTC) - timedelta(seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)).isoformat()
    return f"{coin_requests.EXECUTION_CLAIM_PREFIX}{stamped}:nonce={NONCE}"


@pytest.fixture
def claimed_env(bare_client, monkeypatch):
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    return bare_client


def test_stale_claim_survives_full_mempool_window(claimed_env, scripted_client) -> None:
    """End-to-end through _recover_claimed_attempt: stale nonce claim +
    a mempool window too full to prove absence → claim kept, row untouched."""
    claim = _stale_claim()
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == APPROVED["id"]).first()
        assert row is not None
        row.transaction_hash = claim
    scripted_client["mempool"] = [_entry(nonce=9000 + i) for i in range(_MEMPOOL_SCAN_LIMIT)]

    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim
