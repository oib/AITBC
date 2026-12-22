"""#4432: escrow mempool probes must ask for the node's real page cap (500)
and treat a full window as "cannot tell", never "absent".

The probes asked for ``limit=1000`` while ``GET /rpc/mempool`` clamps to
``max(1, min(limit, 500))`` — ``count`` could never reach the requested
limit, so every ``count >= LIMIT`` truncation guard was dead and a partial
window read as the complete mempool. A tx past the page could then look
absent → duplicate submit / wrong nonce floor.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import aitbc_chain.rpc.escrow_routes as escrow_routes
import aitbc_chain.rpc.escrow_settlement_sweeper_scan as sweeper_scan

JOB_ID = "job-probe-4432"
SENDER = "0x" + "ab" * 20
SETTLEMENT = "0x" + "cd" * 20


@pytest.fixture(autouse=True)
def _rpc_url(monkeypatch):
    monkeypatch.setattr(escrow_routes, "_HUB_RPC_URL", "http://hub.test:8202/rpc")


def _resp(body: dict, status: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json = MagicMock(return_value=body)
    return r


def _mempool(transactions: list, count: int | None = None) -> dict:
    return {
        "transactions": transactions,
        "count": len(transactions) if count is None else count,
        "chain_id": "test",
    }


def _tx(tx_type: str = "ESCROW_LOCK", **payload) -> dict:
    return {"tx_hash": "0x" + "1" * 64, "type": tx_type, "payload": dict(payload)}


def _patch_get(monkeypatch, body: dict, status: int = 200):
    spy = AsyncMock(return_value=_resp(body, status))
    monkeypatch.setattr(escrow_routes.SharedHttpClient, "get", spy)
    return spy


# ---------------------------------------------------------- probe limit


def test_probe_limit_matches_node_cap():
    """Every escrow mempool probe must request <= 500 — the node clamps
    anything larger, so a larger ask silently disables truncation guards."""
    assert escrow_routes._FUNDING_LOCK_MEMPOOL_LIMIT == 500
    assert sweeper_scan._MEMPOOL_PROBE_LIMIT == 500


# ------------------------------------------------ _find_pending_escrow_tx


@pytest.mark.asyncio
async def test_find_pending_full_window_strict_raises(monkeypatch):
    """500 txs back and strict=True: the matching entry may be past the
    page — unknown, never absent."""
    _patch_get(monkeypatch, _mempool([_tx()] * 500))
    with pytest.raises(Exception) as ei:
        await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_RELEASE", strict=True)
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_find_pending_full_window_non_strict_none(monkeypatch):
    _patch_get(monkeypatch, _mempool([_tx()] * 500))
    assert await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_RELEASE") is None


@pytest.mark.asyncio
async def test_find_pending_partial_window_match(monkeypatch):
    """Below the cap the probe is complete — a match returns its hash."""
    body = _mempool([_tx(job_id=JOB_ID, tx_hash="0x" + "2" * 64)])
    body["transactions"][0]["tx_hash"] = "0x" + "2" * 64
    _patch_get(monkeypatch, body)
    found = await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_LOCK", strict=True)
    assert found == "0x" + "2" * 64


@pytest.mark.asyncio
async def test_find_pending_asks_node_cap_not_1000(monkeypatch):
    spy = _patch_get(monkeypatch, _mempool([]))
    await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_LOCK")
    url = spy.call_args.args[0] if spy.call_args.args else spy.call_args.kwargs.get("url", "")
    assert "limit=500" in str(url)
    assert "limit=1000" not in str(url)


@pytest.mark.asyncio
async def test_find_pending_scopes_to_settlement_sender(monkeypatch):
    """#4446: every settlement leg is signed by the settlement account —
    the probe must pass sender= so the 500-entry page covers THAT sender's
    pendings, not just the mempool head."""
    monkeypatch.setattr(escrow_routes, "_get_settlement_address", lambda: SETTLEMENT)
    spy = _patch_get(monkeypatch, _mempool([]))
    await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_LOCK")
    url = str(spy.call_args.args[0])
    assert f"sender={SETTLEMENT}" in url
    assert "limit=500" in url


@pytest.mark.asyncio
async def test_find_pending_unresolvable_address_stays_unscoped(monkeypatch):
    """No settlement address → no sender param; the probe keeps its
    previous unscoped contract rather than guessing a sender."""
    monkeypatch.setattr(escrow_routes, "_get_settlement_address", lambda: None)
    spy = _patch_get(monkeypatch, _mempool([]))
    await escrow_routes._find_pending_escrow_tx(JOB_ID, "ESCROW_LOCK")
    url = str(spy.call_args.args[0])
    assert "sender=" not in url


# ------------------------------------------------ _mempool_nonce_floor


@pytest.mark.asyncio
async def test_nonce_floor_scopes_by_sender(monkeypatch):
    """#4216's sender= filter applies before the limit slice — a 500-entry
    page of the sender's own pendings is the real truncation signal."""
    spy = _patch_get(monkeypatch, _mempool([]))
    assert await escrow_routes._mempool_nonce_floor(SENDER, 7) == 7
    url = str(spy.call_args.args[0])
    assert f"sender={SENDER}" in url
    assert "limit=500" in url


@pytest.mark.asyncio
async def test_nonce_floor_full_window_degrades_to_sealed(monkeypatch):
    """A page at the cap could hide the sender's highest nonce — degrade to
    sealed rather than floor on a partial view."""
    _patch_get(monkeypatch, _mempool([{"type": "T", "from": SENDER, "nonce": 42}] * 500))
    assert await escrow_routes._mempool_nonce_floor(SENDER, 7) == 7


@pytest.mark.asyncio
async def test_nonce_floor_partial_window_fills_the_hole(monkeypatch):
    """#5084 migration: this pin used to encode the highest+1 semantics
    (expected 10). That was the bug — with sealed=7 and only nonce 9
    pending, slots 7 and 8 are unoccupied: nothing signed them or they
    died, either way 7 is free and is the ONLY slot that can land next
    (apply seals sequentially). The floor now fills the lowest hole."""
    txs = [
        {"type": "T", "from": SENDER, "nonce": 9},
        {"type": "T", "from": "0x" + "cd" * 20, "nonce": 99},
    ]
    _patch_get(monkeypatch, _mempool(txs))
    # the foreign 99 is irrelevant (sender-scoped); the sender's own 9 is
    # occupied but 7 and 8 are not — the hole-fill answer is 7, not 10.
    assert await escrow_routes._mempool_nonce_floor(SENDER, 7) == 7


# ------------------------------------------------- lock-path truncation


@pytest.mark.asyncio
async def test_pending_lock_hashes_count_at_cap_returns_none(monkeypatch):
    """count == 500 at the real cap means the tail is unseen — None, never
    a partial set the caller could mistake for complete."""
    _patch_get(monkeypatch, _mempool([{"tx_hash": "0x" + "3" * 64}] * 500, count=500))
    assert await escrow_routes._pending_lock_tx_hashes() is None


@pytest.mark.asyncio
async def test_pending_identical_lock_full_window_returns_none(monkeypatch):
    _patch_get(monkeypatch, _mempool([_tx()] * 500, count=500))
    assert await escrow_routes._pending_identical_lock_hash(_tx(), JOB_ID) is None


@pytest.mark.asyncio
async def test_pending_identical_lock_count_below_cap_scans(monkeypatch):
    other = _tx(job_id="job-other")
    body = _mempool([other])
    body["count"] = 499
    _patch_get(monkeypatch, body)
    # 499 < 500: complete window — the non-matching tx is genuinely absent.
    submitted = _tx(job_id=JOB_ID)
    assert await escrow_routes._pending_identical_lock_hash(submitted, JOB_ID) is None
