"""#5085 pins — a release replay must not sign a second fee sweep while the first is pending.

``_submit_fee_sweep_tx`` dedupes through ``_find_existing_fee_sweep``,
which scans only *sealed* transactions. The release/refund legs already
match mempool-pending entries before re-signing (#2376) — the sweep
never got the same treatment. A release replay (or the settlement
sweeper pass re-driving) before the first sweep seals therefore signs
and submits a second ESCROW_FEE_SWEEP for the same job: two in flight,
both eventually seal, the residue moves twice. And a probe that cannot
tell (full window, unreachable) must fail safe — skip, never sign into
uncertainty; the sweep re-drives on the next pass.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import aitbc_chain.rpc.escrow_routes as escrow_routes
import aitbc_chain.rpc.escrow_routes_submit as submit_mod

JOB_ID = "job-5085"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(escrow_routes, "_HUB_RPC_URL", "http://hub.test:8202/rpc")
    monkeypatch.setenv("ESCROW_FEE_SWEEP_ENABLED", "1")
    monkeypatch.setenv("ESCROW_FEE_RECIPIENT", "0x" + "fe" * 20)
    monkeypatch.setattr("aitbc_chain.rpc.escrow_routes._get_settlement_key", lambda: "0x" + "11" * 32)
    monkeypatch.setattr("aitbc_chain.rpc.escrow_routes._get_settlement_address", lambda: "0x" + "11" * 20)
    monkeypatch.setattr("aitbc_chain.rpc.escrow_routes._chain_id", lambda: "test")


def _resp(body, status: int = 200) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json = MagicMock(return_value=body)
    r.text = ""
    return r


def _pending_sweep_tx(job_id: str = JOB_ID) -> dict:
    return {
        "tx_hash": "0x" + "aa" * 32,
        "type": "ESCROW_FEE_SWEEP",
        "payload": {"job_id": job_id, "action": "escrow_fee_sweep"},
        "from": "0x" + "11" * 20,
        "nonce": 7,
    }


def _patch_get(monkeypatch, handler):
    spy = AsyncMock(side_effect=handler)
    monkeypatch.setattr(escrow_routes.SharedHttpClient, "get", spy)
    return spy


@pytest.mark.asyncio
async def test_pending_sweep_blocks_a_second_signature(monkeypatch):
    """Attack pin: sealed lookup empty, but a sweep for this job is pending
    in the mempool. The retry must not sign a second one."""
    posts = []

    def _get(url, **kw):
        if "transaction_type=ESCROW_FEE_SWEEP" in str(url):
            return _resp([])  # nothing sealed
        if "mempool" in str(url):
            return _resp({"transactions": [_pending_sweep_tx()], "count": 1})
        if "/accounts/" in str(url):
            return _resp({"nonce": 5})
        return _resp({})

    _patch_get(monkeypatch, _get)
    monkeypatch.setattr(
        escrow_routes.SharedHttpClient,
        "post",
        AsyncMock(side_effect=lambda *a, **kw: posts.append((a, kw)) or _resp({"transaction_hash": "0x" + "bb" * 32})),
    )

    result = await submit_mod._submit_fee_sweep_tx(JOB_ID, "contract-1", 1000)

    assert not posts, f"a second sweep was signed+submitted while the first was still pending: {posts}"
    assert result == "0x" + "aa" * 32, f"expected the in-flight hash back, got {result!r}"


@pytest.mark.asyncio
async def test_no_pending_no_sealed_signs_normally(monkeypatch):
    """Control: genuinely nothing in flight — the sweep signs and submits."""
    posts = []

    def _get(url, **kw):
        if "transaction_type=ESCROW_FEE_SWEEP" in str(url):
            return _resp([])
        if "mempool" in str(url):
            return _resp({"transactions": [], "count": 0})
        if "/accounts/" in str(url):
            return _resp({"nonce": 5})
        return _resp({})

    _patch_get(monkeypatch, _get)
    monkeypatch.setattr(
        escrow_routes.SharedHttpClient,
        "post",
        AsyncMock(side_effect=lambda *a, **kw: posts.append((a, kw)) or _resp({"transaction_hash": "0x" + "bb" * 32})),
    )

    result = await submit_mod._submit_fee_sweep_tx(JOB_ID, "contract-1", 1000)
    assert posts, "no sweep submitted even though nothing was in flight"
    assert result == "0x" + "bb" * 32


@pytest.mark.asyncio
async def test_full_window_means_skip_never_sign(monkeypatch):
    """Attack pin companion: a mempool probe at the page cap cannot tell
    whether a sweep is in flight — signing anyway is the same double-sweep
    risk with extra steps. Skip; the next pass re-drives."""
    posts = []

    def _get(url, **kw):
        if "transaction_type=ESCROW_FEE_SWEEP" in str(url):
            return _resp([])
        if "mempool" in str(url):
            return _resp({"transactions": [{"tx_hash": "0x" + "cc" * 32, "type": "T", "payload": {}}] * 500, "count": 500})
        if "/accounts/" in str(url):
            return _resp({"nonce": 5})
        return _resp({})

    _patch_get(monkeypatch, _get)
    monkeypatch.setattr(
        escrow_routes.SharedHttpClient,
        "post",
        AsyncMock(side_effect=lambda *a, **kw: posts.append((a, kw)) or _resp({"transaction_hash": "0x" + "bb" * 32})),
    )

    result = await submit_mod._submit_fee_sweep_tx(JOB_ID, "contract-1", 1000)
    assert not posts, f"signed into an unknowable window: {posts}"
    assert result is None  # skipped, not submitted — the next pass re-drives
