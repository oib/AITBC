"""#5086 pins — the cached nonce counters must not stay past a nonce that never sealed.

The grant/slash signers keep a process-wide scalar nonce cache that only
ever moves forward. The cache exists to serialize within-process
concurrent signers across the admitted-but-unlisted window — but once it
marches past a nonce whose tx silently died (evicted, dropped, node
restart — no refusal, so #5054's drop never fires), every later read
shows the hole while the cache keeps climbing above it. The signer
stalls behind its own dead nonce forever.

Desired semantics: the cache protects only a bounded in-flight window.
While fresh it wins; once stale, a read that disagrees downward resyncs
the cache — the hole is the only slot that can land.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

import coordinator_api.contexts.governance.services.grant_payout as grant_payout
import coordinator_api.contexts.market.services.bond_slashing as bond_slashing

TREASURY = "0x" + "cd" * 20


class _FakeClient:
    """Account read + mempool probe answers, both scriptable."""

    account_nonce: int | None = 5
    mempool: list[dict] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    def get(self, endpoint: str, params: dict | None = None, **_kw: Any) -> Any:
        if "/rpc/account/" in endpoint:
            return {"nonce": type(self).account_nonce}
        return {
            "transactions": list(type(self).mempool),
            "raw_window_size": len(type(self).mempool),
            "raw_window_truncated": False,
        }

    def get_json(self, url: str, params: dict | None = None, **_kw: Any) -> Any:
        return self.get(url, params=params)


@pytest.fixture(autouse=True)
def _patch_clients(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(grant_payout, "AITBCHTTPClient", _FakeClient)
    monkeypatch.setattr(bond_slashing, "AITBCHTTPClient", _FakeClient)
    _FakeClient.account_nonce = 5
    _FakeClient.mempool = []
    yield


@pytest.fixture(autouse=True)
def _reset_caches():
    grant_payout._payout_nonce = None
    bond_slashing._slash_nonce = None
    yield
    grant_payout._payout_nonce = None
    bond_slashing._slash_nonce = None


def _grant_service() -> grant_payout.GrantPayoutService:
    svc = grant_payout.GrantPayoutService.__new__(grant_payout.GrantPayoutService)
    svc.treasury_address = TREASURY
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _bond_service() -> bond_slashing.BondSlashingService:
    svc = bond_slashing.BondSlashingService.__new__(bond_slashing.BondSlashingService)
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def test_stale_cache_resyncs_down_to_the_hole() -> None:
    """Attack pin: the cache marched to 9 behind a tx that never sealed.
    Read says the hole at 7 is free; the cache is long past any in-flight
    window. The next signature must fill 7 — not climb to 10."""
    svc = _grant_service()
    # the dead batch: cache at 9, but the mempool shows only 5,6 occupied
    # (7 never landed, 8/9 died silently) — the hole-fill read says 7
    grant_payout._payout_nonce = 9
    grant_payout._payout_nonce_ts = time.monotonic() - 3600  # an hour stale
    _FakeClient.account_nonce = 5
    _FakeClient.mempool = [{"from": TREASURY, "nonce": n} for n in (5, 6)]

    chosen = asyncio.run(svc._get_nonce(TREASURY))
    assert chosen == 7, f"chose {chosen} — still marching past the hole at 7, the stall never ends"


def test_fresh_cache_still_protects_the_in_flight_window() -> None:
    """Control: cache at 7 seconds after signing — the read can't see the
    just-submitted tx yet, so the cache MUST win or a concurrent signer
    re-signs the same slot."""
    svc = _grant_service()
    grant_payout._payout_nonce = 7
    grant_payout._payout_nonce_ts = time.monotonic()
    _FakeClient.account_nonce = 5
    _FakeClient.mempool = [{"from": TREASURY, "nonce": n} for n in (5, 6)]

    chosen = asyncio.run(svc._get_nonce(TREASURY))
    assert chosen == 8, f"chose {chosen} — the in-flight window is unprotected, concurrent signers collide"


def test_read_ahead_of_cache_takes_over() -> None:
    """Control: everything sealed normally — the read moved past the cache,
    the cache follows it."""
    svc = _grant_service()
    grant_payout._payout_nonce = 7
    grant_payout._payout_nonce_ts = time.monotonic() - 3600
    _FakeClient.account_nonce = 12
    _FakeClient.mempool = []

    chosen = asyncio.run(svc._get_nonce(TREASURY))
    assert chosen == 12


def test_slash_cache_resyncs_the_same_way() -> None:
    """Attack pin: the slash signer shares the shape."""
    svc = _bond_service()
    bond_slashing._slash_nonce = 9
    bond_slashing._slash_nonce_ts = time.monotonic() - 3600
    _FakeClient.account_nonce = 5
    _FakeClient.mempool = [{"from": TREASURY, "nonce": n} for n in (5, 6)]

    chosen = asyncio.run(svc._get_nonce(TREASURY))
    assert chosen == 7, f"slash chose {chosen} — still marching past the hole"


def test_slash_fresh_cache_still_protects() -> None:
    """Control: fresh slash cache wins."""
    svc = _bond_service()
    bond_slashing._slash_nonce = 7
    bond_slashing._slash_nonce_ts = time.monotonic()
    _FakeClient.account_nonce = 5
    _FakeClient.mempool = [{"from": TREASURY, "nonce": n} for n in (5, 6)]

    chosen = asyncio.run(svc._get_nonce(TREASURY))
    assert chosen == 8
