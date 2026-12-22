"""#5040: a zero-quota IPFS subscription is charged yet can never serve
a byte — validation must refuse it from the v41 rung.

Pre-rung the base rule only required non-negative quota_bytes, so a
zero-quota purchase validated, sealed, and charged the buyer (value > 0
is enforced independently) for a subscription that can never be active
— any pin of size > 0 exceeds a zero quota.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc_chain.base_models import Account, Block
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "ait-test-5040"
V40 = 40
V41 = 41

HONEST_ISLAND = "ait-hub.aitbc.bubuit.net-island"
SENDER_KEY_HEX = "0x" + "ab" * 32
SENDER = derive_ethereum_address(SENDER_KEY_HEX)
TREASURY = "0x" + "22" * 20


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    with Session(engine) as s:
        s.add(Account(chain_id=CHAIN, address=SENDER, balance=10**15, nonce=0))
        s.add(Account(chain_id=CHAIN, address=TREASURY, balance=0, nonce=0))
        s.add(
            Block(
                chain_id=CHAIN,
                height=4,
                hash="0xparent",
                parent_hash="0x00",
                proposer=SENDER,
                timestamp=datetime(2026, 1, 1),
                tx_count=0,
            )
        )
        s.commit()
        yield s


def _tx(**payload_overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "island_id": HONEST_ISLAND,
        "duration_blocks": 100000,
        "quota_bytes": 10_737_418_240,
    }
    payload.update(payload_overrides)
    tx: dict[str, Any] = {
        "from": SENDER,
        "to": TREASURY,
        "amount": 360_000_000,
        "value": 360_000_000,
        "fee": 1,
        "nonce": 0,
        "type": "IPFS_SUBSCRIPTION",
        "payload": payload,
        "chain_id": CHAIN,
    }
    from aitbc_chain.rpc.utils import sign_transaction_data

    tx["signature"] = sign_transaction_data(tx, SENDER_KEY_HEX)
    return tx


def _validate(session, tx, version):
    st = StateTransition()
    return st.validate_transaction(session, CHAIN, tx, "0xtesthash5040", block_version=version, block_height=5)


def test_v41_zero_quota_refused(session):
    """The row's defect: a charged subscription with zero quota is useless."""
    ok, why = _validate(session, _tx(quota_bytes=0), V41)
    assert not ok, "v41 must refuse a zero-quota subscription at validation"
    assert "quota" in why.lower()


def test_v40_zero_quota_still_validates(session):
    """Pre-rung replay is byte-identical: the same envelope passes below
    the activation height (its sealed fate is the historical record)."""
    ok, why = _validate(session, _tx(quota_bytes=0), V40)
    assert ok, f"v40 control should pass, got: {why}"


def test_v41_positive_quota_passes(session):
    """The honest purchase shape — the real fleet buy — is unaffected."""
    ok, why = _validate(session, _tx(), V41)
    assert ok, f"honest purchase must pass at v41, got: {why}"


def test_v41_negative_quota_refused(session):
    """Negative was always refused — regression control."""
    ok, _ = _validate(session, _tx(quota_bytes=-1), V41)
    assert not ok


def test_v41_quota_one_passes(session):
    """Boundary: the smallest positive quota is valid."""
    ok, why = _validate(session, _tx(quota_bytes=1), V41)
    assert ok, f"quota_bytes=1 must pass, got: {why}"
