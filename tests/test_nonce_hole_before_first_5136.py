"""#5136 pins — faucet signer and the shared first_free_nonce helper.

The faucet's get_nonce computed max+1 over the waiting set: with the hole at
the account nonce itself (account 297, waiting {298, 299}) it signed 300 —
above a hole nobody will fill, so nothing afterwards can seal. The shared
helper walks from the sealed nonce: 297 is the only slot that can land.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from aitbc.crypto.nonce_selection import first_free_nonce
from aitbc.crypto.transaction_service import FaucetTransactionService, TransactionService

ADDR = "0x" + "ab" * 20


class _RecordingClient:
    payload: Any = {}

    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    def get(self, endpoint: str, params: dict | None = None, **_kw: Any) -> Any:
        return type(self).payload


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("aitbc.network.AITBCHTTPClient", _RecordingClient)
    yield


def _faucet() -> FaucetTransactionService:
    svc = FaucetTransactionService.__new__(FaucetTransactionService)
    svc.rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    svc.logger = MagicMock()
    return svc


def _mempool_view(nonces: tuple[int, ...]) -> dict:
    return {
        "nonce_view_complete": True,
        "transactions": [{"from": ADDR, "nonce": n} for n in nonces],
    }


def test_helper_fills_the_hole_at_the_account_nonce() -> None:
    assert first_free_nonce(297, [298, 299]) == 297


def test_helper_fills_holes_between_entries() -> None:
    assert first_free_nonce(297, [297, 298, 300]) == 299


def test_helper_contiguous_signs_above_highest() -> None:
    assert first_free_nonce(297, [297, 298]) == 299


def test_helper_ignores_dead_entries_below_the_floor() -> None:
    """Entries below the sealed nonce can never be signed — they are dead
    weight, not holes to fill."""
    assert first_free_nonce(297, [295, 297]) == 298


def test_faucet_fills_the_hole_before_the_first_waiting_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    """The auditor's exact case: account nonce 297, waiting {298, 299} —
    the faucet must sign 297, never 300."""
    monkeypatch.setattr(TransactionService, "get_nonce", lambda self, address: 297)
    _RecordingClient.payload = _mempool_view((298, 299))
    svc = _faucet()
    result = svc.get_nonce(ADDR)
    assert result == 297, f"faucet signed {result} — above the hole at 297, that nonce can never seal"


def test_faucet_contiguous_waiting_signs_above_highest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: no hole — account 297, waiting {297, 298} — signs 299."""
    monkeypatch.setattr(TransactionService, "get_nonce", lambda self, address: 297)
    _RecordingClient.payload = _mempool_view((297, 298))
    svc = _faucet()
    assert svc.get_nonce(ADDR) == 299
