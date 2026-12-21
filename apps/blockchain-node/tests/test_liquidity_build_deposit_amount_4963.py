"""#4963: ``POST /rpc/liquidity/build-deposit`` accepted ``amount: 0``.

S99 leg 2 caught ``aitbc liquidity build-deposit --amount 0`` returning an
unsigned tx with ``amount``/``value`` 0 and exit 0. The chain transition
already refuses non-positive deposits at apply time
(``liquidity_transition``: "deposit amount must be positive"), so the
builder was handing out a transaction that could only fail later — the
route now validates ``amount > 0`` at the model layer (422), matching the
``bridge.py`` ``Field(gt=0)`` convention.
"""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from aitbc_chain.base_models import Account
from aitbc_chain.rpc.routers import liquidity as liquidity_router

_ADDRESS = "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb"


def test_build_deposit_request_rejects_zero_and_negative_amount():
    for bad in (0, -1, -36_000_000):
        with pytest.raises(ValidationError):
            liquidity_router.BuildDepositRequest(address=_ADDRESS, amount=bad)


def test_build_deposit_request_accepts_positive_amount():
    body = liquidity_router.BuildDepositRequest(address=_ADDRESS, amount=36_000_000)
    assert body.amount == 36_000_000


def test_build_deposit_route_still_builds_for_positive_amount(session, monkeypatch):
    session.add(Account(chain_id="test-chain", address=_ADDRESS, balance=1_000_000, nonce=3))
    session.commit()
    stored = session.get(Account, ("test-chain", _ADDRESS)).address
    monkeypatch.setattr(liquidity_router, "session_scope", lambda cid: contextlib.nullcontext(session))

    body = liquidity_router.BuildDepositRequest(address=stored, amount=36_000_000)
    result = liquidity_router.build_deposit(MagicMock(), body, chain_id="test-chain")

    tx = result["transaction"]
    assert tx["type"] == "LIQUIDITY_DEPOSIT"
    assert tx["amount"] == 36_000_000
    assert tx["value"] == 36_000_000
    assert tx["nonce"] == 3
