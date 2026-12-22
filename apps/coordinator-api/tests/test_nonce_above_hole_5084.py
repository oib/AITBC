"""#5084 pins — the grant treasury read must fill the nonce hole, not sign above it.

``_pending_mempool_nonce`` returned highest-pending + 1. With a hole in
the treasury's pending set (sealed 5, pending {5,6,8}) the read says 9 —
a nonce that can never seal until 7 does, stalling every later grant
payout behind the hole. The lowest free slot at or above the sealed
floor is the only signable answer.
"""

from __future__ import annotations

from typing import Any

import pytest

from coordinator_api.contexts.governance.services.grant_payout import GrantPayoutService
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService

TREASURY = "0x" + "cd" * 20


class _RecordingClient:
    payload: Any = {"transactions": [], "raw_window_size": 0, "raw_window_truncated": False}

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    def get(self, endpoint: str, params: dict | None = None, **_kw: Any) -> Any:
        return type(self).payload

    def get_json(self, url: str, params: dict | None = None, **_kw: Any) -> Any:
        return self.get(url, params=params)


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient", _RecordingClient)
    monkeypatch.setattr("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient", _RecordingClient)
    _RecordingClient.payload = {"transactions": [], "raw_window_size": 0, "raw_window_truncated": False}
    yield


def _grant_service() -> GrantPayoutService:
    svc = GrantPayoutService.__new__(GrantPayoutService)
    svc.treasury_address = TREASURY
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _mempool(entries: list[dict]) -> dict:
    return {
        "transactions": entries,
        "raw_window_size": len(entries),
        "raw_window_truncated": False,
    }


def test_pending_read_reports_the_hole_not_above_it() -> None:
    """Attack pin: pending {5,6,8} — the signable answer is the hole at 7.
    Reporting 9 signs a payout that stalls behind the hole forever."""
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in (5, 6, 8)])
    svc = _grant_service()
    result = svc._pending_mempool_nonce(TREASURY)
    assert result == 7, f"read reported {result} — above the hole, that nonce can never seal until 7 does"


def test_contiguous_pending_reports_above_highest() -> None:
    """Control: pending {5,6,7} — no hole, next is 8."""
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in (5, 6, 7)])
    svc = _grant_service()
    assert svc._pending_mempool_nonce(TREASURY) == 8


def test_empty_pending_reports_none() -> None:
    """Control: nothing pending — the read stays out of the way (None)."""
    _RecordingClient.payload = _mempool([])
    svc = _grant_service()
    assert svc._pending_mempool_nonce(TREASURY) is None


def _bond_service() -> BondSlashingService:
    svc = BondSlashingService.__new__(BondSlashingService)
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def test_slash_signer_read_reports_the_hole_not_above_it() -> None:
    """Attack pin: the slash signer shares the shape — pending {5,6,8}
    must read as the hole at 7, never 9."""
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in (5, 6, 8)])
    svc = _bond_service()
    result = svc._pending_mempool_nonce(TREASURY)
    assert result == 7, f"read reported {result} — above the hole, that nonce can never seal until 7 does"


def test_slash_signer_contiguous_reports_above_highest() -> None:
    """Control: pending {5,6,7} — no hole, next is 8."""
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in (5, 6, 7)])
    svc = _bond_service()
    assert svc._pending_mempool_nonce(TREASURY) == 8
