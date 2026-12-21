"""#4966: ``/rpc/liquidity/build-*`` left ``fee``/``lock_days``/``pool_id``
unvalidated — the builder echoed them into unsigned txs that the chain's
v31/v32 gates would only refuse later.

Chain contract mirrored here (state_transition_validation /
liquidity_transition, firsthand audit):

- ``fee``: JSON int, ``>= 0`` (v32 ``_vt_nonnegative_amounts``) — generic,
  applies to every tx type, so all three build models get ``ge=0``.
- ``lock_days`` (deposit only): int in ``[0, 36500]`` (v31
  ``_vt_liquidity_payload_v31``; apply also rejects negative/overflow).
- ``pool_id`` (deposit): non-empty string — ``_vt_liquidity`` rejects a
  falsy ``pool_id`` and v31 requires ``str``. Claim/withdraw carry
  ``pool_id`` for record-keeping only (stake lookup gates the real pool),
  so they keep plain ``str``.
"""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from aitbc_chain.base_models import Account
from aitbc_chain.rpc.routers import liquidity as liquidity_router

_ADDRESS = "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb"


def _deposit(**over):
    kwargs = {"address": _ADDRESS, "amount": 36_000_000, **over}
    return liquidity_router.BuildDepositRequest(**kwargs)


@pytest.mark.parametrize("bad", [-1, 36501, 100_000])
def test_build_deposit_lock_days_out_of_range_rejected(bad):
    with pytest.raises(ValidationError):
        _deposit(lock_days=bad)


@pytest.mark.parametrize("good", [0, 1, 36500])
def test_build_deposit_lock_days_bounds_accepted(good):
    assert _deposit(lock_days=good).lock_days == good


def test_build_deposit_empty_pool_id_rejected():
    with pytest.raises(ValidationError):
        _deposit(pool_id="")


def test_build_deposit_negative_fee_rejected():
    with pytest.raises(ValidationError):
        _deposit(fee=-1)


@pytest.mark.parametrize("model", ["BuildClaimRequest", "BuildWithdrawRequest"])
def test_sibling_build_models_reject_negative_fee(model):
    cls = getattr(liquidity_router, model)
    with pytest.raises(ValidationError):
        cls(address=_ADDRESS, stake_id="liq_x", fee=-1)


def test_build_deposit_route_echoes_validated_fields(session, monkeypatch):
    session.add(Account(chain_id="test-chain", address=_ADDRESS, balance=1_000_000, nonce=3))
    session.commit()
    stored = session.get(Account, ("test-chain", _ADDRESS)).address
    monkeypatch.setattr(liquidity_router, "session_scope", lambda cid: contextlib.nullcontext(session))

    body = _deposit(address=stored, lock_days=30, pool_id="alpha", fee=2)
    result = liquidity_router.build_deposit(MagicMock(), body, chain_id="test-chain")

    tx = result["transaction"]
    assert tx["payload"]["lock_days"] == 30
    assert tx["payload"]["pool_id"] == "alpha"
    assert tx["fee"] == 2
