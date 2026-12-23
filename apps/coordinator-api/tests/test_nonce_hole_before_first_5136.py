"""#5136 pins — a hole before the first waiting nonce must be filled, not skipped.

#5084 taught the slash/grant reads to walk up from the lowest *waiting* nonce.
The auditor's case: account nonce 297, waiting {298, 299} — the hole at 297 is
the usual case (the oldest transaction is the one that expires or is refused),
and the walk never looks at it. The read must start at the account nonce: 297
is the only slot that can land.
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


def _mempool(entries: list[dict]) -> dict:
    return {
        "transactions": entries,
        "raw_window_size": len(entries),
        "raw_window_truncated": False,
    }


def _pending(entries_nonces: tuple[int, ...]) -> None:
    _RecordingClient.payload = _mempool([{"from": TREASURY, "nonce": n} for n in entries_nonces])


def _grant_service() -> GrantPayoutService:
    svc = GrantPayoutService.__new__(GrantPayoutService)
    svc.treasury_address = TREASURY
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _bond_service() -> BondSlashingService:
    svc = BondSlashingService.__new__(BondSlashingService)
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def test_grant_fills_the_hole_before_the_first_waiting_nonce() -> None:
    """The auditor's exact case: account nonce 297, waiting {298, 299} —
    the signable answer is 297. Anything else stalls behind the hole."""
    _pending((298, 299))
    svc = _grant_service()
    result = svc._pending_mempool_nonce(TREASURY, floor=297)
    assert result == 297, f"read reported {result} — the hole at the account nonce stays open and nothing seals"


def test_slash_fills_the_hole_before_the_first_waiting_nonce() -> None:
    _pending((298, 299))
    svc = _bond_service()
    result = svc._pending_mempool_nonce(TREASURY, floor=297)
    assert result == 297, f"read reported {result} — the hole at the account nonce stays open and nothing seals"


def test_grant_hole_between_waiting_entries_still_filled() -> None:
    """Control: the #5084 case must not regress — floor 5, waiting {5,6,8}
    fills the hole at 7."""
    _pending((5, 6, 8))
    svc = _grant_service()
    assert svc._pending_mempool_nonce(TREASURY, floor=5) == 7


def test_slash_contiguous_waiting_signs_above_highest() -> None:
    """Control: floor 297, waiting {297, 298} — no hole, next is 299."""
    _pending((297, 298))
    svc = _bond_service()
    assert svc._pending_mempool_nonce(TREASURY, floor=297) == 299


def test_floorless_read_degrades_to_the_waiting_range() -> None:
    """Control: without a sealed floor (the account read failed) the lowest
    waiting nonce remains the best available start — the #5084 behavior."""
    _pending((5, 6, 8))
    svc = _grant_service()
    assert svc._pending_mempool_nonce(TREASURY) == 7
