"""#5050 pins — a disputed bounty can never be paid or refunded.

Disputing freezes the bounty: verify refuses to pay (409) and expire
refuses to refund (409) — correctly, the outcome is contested. But no
route resolves the contest, so the locked escrow sits frozen forever:
the submitter can't be paid even if the operator agrees the work was
good, and the creator can't be refunded even if the operator agrees it
wasn't.

Desired behaviour (pinned here): an operator-signed ``resolve`` action —
``resolution: "pay"`` pays the disputed submission exactly like a verify
approval, ``resolution: "refund"`` returns the remaining lock to the
creator like an expire refund. And the dispute itself must bind its
submission to its bounty: today the dispute lookup matches submission_id
per chain only, so disputing bounty B can drag a submission made to
bounty A into the dispute (#2638-class).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine, select
from sqlmodel.pool import StaticPool

from aitbc_chain.base_models import BountyContract, BountySubmissionRecord, Transaction, _to_ait_address
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account
from aitbc_chain.rpc import bounty

CHAIN = "test"

USER_KEY = keys.PrivateKey(b"\x11" * 32)
USER = USER_KEY.public_key.to_checksum_address()
OP_KEY = keys.PrivateKey(b"\x33" * 32)
OP_ADDR = OP_KEY.public_key.to_checksum_address()
SUBMITTER_KEY = keys.PrivateKey(b"\x44" * 32)
SUBMITTER = SUBMITTER_KEY.public_key.to_checksum_address()


def _sign(message: dict[str, Any], key: keys.PrivateKey) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _signed_operator_body(fields: dict[str, Any]) -> dict[str, Any]:
    return {**fields, "signature": _sign(fields, OP_KEY)}


@pytest.fixture(name="engine")
def engine_fixture():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def rpc_db(engine, monkeypatch):
    @contextmanager
    def _session_scope(*args, **kwargs):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(bounty, "session_scope", _session_scope)
    monkeypatch.setattr(settings, "state_transition_v17_height", 1)
    queued: list[dict[str, Any]] = []

    def _fake_queue(**kwargs):
        queued.append(kwargs)
        return "0x" + "ab" * 32

    monkeypatch.setattr(bounty, "queue_protocol_transfer", _fake_queue)
    monkeypatch.setenv("AGENT_ECONOMICS_OPERATOR_ADDRESS", OP_ADDR)
    return engine, queued, monkeypatch


def _seed_creator(engine, balance: int = 10**9) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(USER), balance=balance, nonce=0))
        session.commit()


def _seed_confirmed_lock(engine, bounty_id: str, amount: int, block_height: int = 1) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + keccak(bounty_id.encode()).hex()[:64],
                block_height=block_height,
                sender=_to_ait_address(USER),
                recipient=bounty.bounty_escrow_address(),
                value=amount,
                type="BOUNTY_LOCK",
                payload={"bounty_id": bounty_id},
            )
        )
        session.commit()


def _deploy(bounty_id: str, *, amount: int = 100) -> dict[str, Any]:
    body = {"bounty_id": bounty_id, "user_address": USER, "reward_amount": amount, "chain_id": CHAIN}
    return bounty.deploy_bounty(Mock(), _signed_operator_body(body))


def _submit(bounty_id: str, submission_id: str) -> dict[str, Any]:
    body = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "user_address": SUBMITTER,
        "chain_id": CHAIN,
    }
    return bounty.submit_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _dispute(bounty_id: str, submission_id: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"bounty_id": bounty_id, "chain_id": CHAIN}
    if submission_id:
        body["submission_id"] = submission_id
    return bounty.dispute_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _resolve(bounty_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    body = {"bounty_id": bounty_id, "chain_id": CHAIN, **fields}
    return bounty.resolve_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _bounty_row(engine, bounty_id: str) -> BountyContract | None:
    with Session(engine) as session:
        return session.exec(
            select(BountyContract).where(BountyContract.chain_id == CHAIN, BountyContract.bounty_id == bounty_id)
        ).first()


def _submission_row(engine, submission_id: str) -> BountySubmissionRecord | None:
    with Session(engine) as session:
        return session.exec(
            select(BountySubmissionRecord).where(
                BountySubmissionRecord.chain_id == CHAIN,
                BountySubmissionRecord.submission_id == submission_id,
            )
        ).first()


def _disputed_bounty(rpc_db, bounty_id: str = "b-1", submission_id: str = "s-1", amount: int = 100):
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _deploy(bounty_id, amount=amount)
    _seed_confirmed_lock(engine, bounty_id, amount)
    _submit(bounty_id, submission_id)
    _dispute(bounty_id, submission_id)
    return engine, queued


def test_resolve_pay_completes_like_a_verify(rpc_db):
    """Attack pin: operator upholds the submission — the disputed lock pays
    out to the submitter exactly as a verify approval would."""
    engine, queued = _disputed_bounty(rpc_db)
    resp = _resolve("b-1", {"resolution": "pay", "submission_id": "s-1"})

    row = _bounty_row(engine, "b-1")
    assert row is not None and row.status == "completed"
    sub = _submission_row(engine, "s-1")
    assert sub is not None and sub.status == "verified"
    payout = [q for q in queued if q.get("tx_type") == "BOUNTY_PAYOUT"]
    assert payout, f"no payout queued: {queued}"
    assert payout[-1]["recipient"] == SUBMITTER
    assert payout[-1]["amount"] == 100
    assert resp.get("transaction_hash")


def test_resolve_refund_returns_the_lock(rpc_db):
    """Attack pin: operator sides with the creator — the remaining lock
    refunds exactly like an expire refund, no deadline needed."""
    engine, queued = _disputed_bounty(rpc_db)
    resp = _resolve("b-1", {"resolution": "refund"})

    row = _bounty_row(engine, "b-1")
    assert row is not None and row.status in ("expired", "resolved")
    assert row.remaining_amount == 0
    refund = [q for q in queued if q.get("tx_type") == "BOUNTY_REFUND"]
    assert refund, f"no refund queued: {queued}"
    assert refund[-1]["recipient"] == USER
    assert refund[-1]["amount"] == 100
    assert resp.get("transaction_hash")


def test_resolve_refuses_a_non_disputed_bounty(rpc_db):
    """Control: resolve is a dispute exit, not a parallel payout path —
    an active bounty must refuse it."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _deploy("b-live", amount=100)
    _seed_confirmed_lock(engine, "b-live", 100)
    _submit("b-live", "s-live")

    with pytest.raises(HTTPException) as exc:
        _resolve("b-live", {"resolution": "pay", "submission_id": "s-live"})
    assert "disputed" in str(exc.value).lower() or "409" in str(exc.value)
    assert not [q for q in queued if q.get("tx_type") == "BOUNTY_PAYOUT"]


def test_resolve_requires_operator_signature(rpc_db):
    """Control: an unsigned resolve is refused — this is a money action."""
    engine, queued = _disputed_bounty(rpc_db)
    with pytest.raises(HTTPException):
        bounty.resolve_bounty(
            Mock(), "b-1", {"bounty_id": "b-1", "chain_id": CHAIN, "resolution": "pay", "submission_id": "s-1"}
        )
    assert not [q for q in queued if q.get("tx_type") == "BOUNTY_PAYOUT"]


def test_dispute_does_not_drag_another_bountys_submission(rpc_db):
    """Attack pin (the bind half): submissions s-A belongs to bounty A.
    Disputing bounty B while naming s-A must leave s-A untouched."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _deploy("b-A", amount=100)
    _seed_confirmed_lock(engine, "b-A", 100)
    _deploy("b-B", amount=50)
    _seed_confirmed_lock(engine, "b-B", 50)
    _submit("b-A", "s-A")

    _dispute("b-B", "s-A")

    sub = _submission_row(engine, "s-A")
    assert sub is not None
    assert sub.status != "disputed", "disputing bounty B marked bounty A's submission disputed"
