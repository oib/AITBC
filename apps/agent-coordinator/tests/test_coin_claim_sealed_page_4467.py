"""#4467 pins — the sealed half of claim recovery must page, not read one window.

``scan_claimed_attempt_on_chain`` read ``/rpc/transactions`` with only
``sender``+``recipient`` — the node default newest-first ``limit=100``.
100+ newer sealed faucet payouts to the same recipient pushed the claimed
payout out of the window; the scan reported "absent", the stale claim was
released and the request paid twice (agent-coordinator ``_finish_claimed_
coin_request`` and CLI ``coin-requests reopen`` share this helper).

Fixes pinned here:

- sealed history pages newest->oldest with the ``before_id`` cursor; a
  payout on page 2+ is still found (the exploit shape: hidden on page 1);
- a short/empty page proves exhaustion -> None (honest absence);
- a capped scan (page cap reached) or a full page without a cursor ->
  "keep", never absence;
- an unparseable sealed body -> "keep".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from aitbc.coin_request_claims import (
    _SEALED_SCAN_MAX_PAGES,
    _SEALED_SCAN_PAGE_SIZE,
    scan_claimed_attempt_on_chain,
)
from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from agent_app.routers import coin_requests

from .conftest import (
    PAYOUT,
    FakeTransactionService,
    store_request,
    stored_request,
)

APPROVED = {"id": "req-4467", "amount": PAYOUT, "wallet_address": "0xf3290d4F0D96a2Dd231C44362c57d5ad0AF0A281"}
GENESIS = "0xF5A930bBC90c15dB0bbf28f8485D18eEf24c3F43"  # FakeTransactionService.genesis_address
NONCE = 7


def _sealed_payout(tx_id: int, nonce: int = NONCE, tx_hash: str | None = None) -> dict:
    """A normalized sealed /rpc/transactions row for our payout."""
    return {
        "transaction_id": tx_id,
        "tx_hash": tx_hash or f"0xseal{tx_id}",
        "sender": GENESIS,
        "recipient": APPROVED["wallet_address"],
        "nonce": nonce,
        "value": PAYOUT,
        "type": "TRANSFER",
        "status": "confirmed",
        "block_height": 1000 + tx_id,
    }


def _noise(tx_id: int) -> dict:
    """A newer sealed payout to the SAME recipient — different nonce, so it
    never matches, but it fills the sender+recipient window."""
    return _sealed_payout(tx_id, nonce=9000 + tx_id)


@pytest.fixture
def paged_client(monkeypatch):
    """Page-aware AITBCHTTPClient: serves ``pages`` in order for
    /rpc/transactions, honouring the before_id cursor so tests can script
    arbitrary history shapes. Mempool always answers empty."""
    state: dict = {"pages": [], "calls": [], "fallback": []}

    class _Paged:
        def __init__(self, *_a, **_k) -> None:
            self.calls: list[tuple[str, dict | None]] = []
            state["client"] = self

        def get_json(self, path, params=None):
            self.calls.append((path, params))
            state["calls"].append((path, params))
            if path == "/rpc/mempool":
                return {"success": True, "transactions": [], "count": 0}
            if path == "/rpc/transactions":
                params = params or {}
                if state["pages"]:
                    return state["pages"].pop(0)
                before = params.get("before_id")
                if before is not None:
                    # Honour the cursor: only rows with id < before_id.
                    rows = [r for r in state["fallback"] if r["transaction_id"] < int(before)]
                    return rows[:_SEALED_SCAN_PAGE_SIZE]
                return state["fallback"][:_SEALED_SCAN_PAGE_SIZE]
            return {"transactions": []}

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _Paged, raising=False)
    return state


def _tx_service() -> SimpleNamespace:
    return SimpleNamespace(genesis_address=GENESIS, rpc_url="http://rpc.test")


def _scan() -> str | None:
    return scan_claimed_attempt_on_chain(APPROVED["id"], NONCE, PAYOUT, APPROVED["wallet_address"], tx_service=_tx_service())


def _full_noise_page(start_id: int) -> list[dict]:
    """One full page of noise, newest-first ids descending from start_id."""
    return [_noise(start_id - i) for i in range(_SEALED_SCAN_PAGE_SIZE)]


def test_sealed_payout_on_second_page_is_found(paged_client) -> None:
    """The exploit shape inverted: the claimed payout sits behind a FULL
    first page of newer same-recipient rows. The old single-page read
    reported absence; paging must recover the hash."""
    paged_client["pages"] = [
        _full_noise_page(10_000),
        [_noise(9_000), _sealed_payout(8_999, tx_hash="0xpaid-claim")],
    ]

    found = _scan()
    assert found == "0xpaid-claim"
    tx_calls = [c for c in paged_client["calls"] if c[0] == "/rpc/transactions"]
    assert len(tx_calls) == 2
    assert "before_id" not in (tx_calls[0][1] or {})
    assert int((tx_calls[1][1] or {}).get("before_id")) == 10_000 - _SEALED_SCAN_PAGE_SIZE + 1


def test_sealed_absent_only_after_short_page(paged_client) -> None:
    """Full page then a short page -> history exhausted -> honest absence."""
    paged_client["pages"] = [_full_noise_page(10_000), [_noise(100), _noise(99)]]

    assert _scan() is None


def test_sealed_payout_buried_past_page_cap_is_keep(paged_client) -> None:
    """Every page full of noise and the payout never found: the cap must
    return 'keep' — the scan cannot prove the claim dead."""
    paged_client["fallback"] = [_noise(1_000_000 - i) for i in range(_SEALED_SCAN_PAGE_SIZE * _SEALED_SCAN_MAX_PAGES)]

    assert _scan() == "keep"
    tx_calls = [c for c in paged_client["calls"] if c[0] == "/rpc/transactions"]
    assert len(tx_calls) == _SEALED_SCAN_MAX_PAGES


def test_sealed_full_page_without_cursor_is_keep(paged_client) -> None:
    """A full page whose rows carry no transaction_id gives no cursor —
    absence past it is unprovable -> 'keep', and the scan stops."""
    paged_client["pages"] = [
        [
            {
                "tx_hash": f"0xn{i}",
                "sender": GENESIS,
                "recipient": APPROVED["wallet_address"],
                "nonce": 9000 + i,
                "value": PAYOUT,
                "type": "TRANSFER",
                "status": "confirmed",
                "block_height": 1,
            }
            for i in range(_SEALED_SCAN_PAGE_SIZE)
        ]
    ]

    assert _scan() == "keep"
    tx_calls = [c for c in paged_client["calls"] if c[0] == "/rpc/transactions"]
    assert len(tx_calls) == 1


def test_sealed_unparseable_body_is_keep(paged_client, monkeypatch) -> None:
    """A sealed response that is neither list nor {transactions: [...]} can
    never prove absence."""

    class _Bad:
        def __init__(self, *_a, **_k) -> None:
            pass

        def get_json(self, path, params=None):
            if path == "/rpc/mempool":
                return {"transactions": []}
            if path == "/rpc/transactions":
                return {"unexpected": "shape"}
            return {}

    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _Bad, raising=False)
    assert _scan() == "keep"


# --- recovery-level: a buried sealed payout must keep the claim -------------


def _stale_claim() -> str:
    stamped = (datetime.now(UTC) - timedelta(seconds=coin_requests.EXECUTION_CLAIM_LIVE_SECONDS + 60)).isoformat()
    return f"{coin_requests.EXECUTION_CLAIM_PREFIX}{stamped}:nonce={NONCE}"


@pytest.fixture
def claimed_env(bare_client, monkeypatch):
    with agent_db.get_db_session() as session:
        store_request(session, APPROVED, CoinRequestStatus.APPROVED)
    monkeypatch.setattr(coin_requests, "TransactionService", FakeTransactionService)
    return bare_client


def test_stale_claim_survives_buried_sealed_payout(claimed_env, paged_client) -> None:
    """End-to-end through _recover_claimed_attempt: stale nonce claim +
    sealed history too deep to prove absence -> claim kept, row untouched."""
    claim = _stale_claim()
    with agent_db.get_db_session() as session:
        row = session.query(CoinRequest).filter(CoinRequest.id == APPROVED["id"]).first()
        assert row is not None
        row.transaction_hash = claim
    paged_client["fallback"] = [_noise(1_000_000 - i) for i in range(_SEALED_SCAN_PAGE_SIZE * _SEALED_SCAN_MAX_PAGES)]

    assert coin_requests._recover_claimed_attempt(APPROVED["id"], claim, PAYOUT, APPROVED["wallet_address"]) is None
    assert stored_request(APPROVED["id"]).transaction_hash == claim
