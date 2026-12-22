"""#5052: bounty verify must require a real boolean for ``verified``.

``bool(payload.get("verified"))`` made the STRING "false" truthy — an
operator signing a rejection through client tooling that stringifies its
booleans approved the payout instead. Money verdicts never coerce: the
key must be present and a JSON boolean; anything else is a 400.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi import HTTPException
from sqlmodel import Session, create_engine, select
from sqlmodel.pool import StaticPool

from aitbc_chain.base_models import BountyContract, BountySubmissionRecord, Transaction, _to_ait_address
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account
from aitbc_chain.rpc import bounty

CHAIN = "test"  # whitelisted by the conftest _allow_test_chain_ids fixture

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
                status="confirmed",
            )
        )
        session.commit()


def _deploy(rpc_db, bounty_id: str, amount: int = 100) -> None:
    engine, _, _ = rpc_db
    _seed_creator(engine)
    body = {"bounty_id": bounty_id, "user_address": USER, "reward_amount": amount, "chain_id": CHAIN}
    bounty.deploy_bounty(Mock(), _signed_operator_body(body))
    _seed_confirmed_lock(engine, bounty_id, amount)


def _submit(rpc_db, bounty_id: str, submission_id: str) -> None:
    body = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "user_address": SUBMITTER,
        "chain_id": CHAIN,
    }
    bounty.submit_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _verify_raw(bounty_id: str, submission_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    body = {"bounty_id": bounty_id, "submission_id": submission_id, "chain_id": CHAIN, **fields}
    return bounty.verify_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _resolve_values(rpc_db, bounty_id: str, submission_id: str) -> dict[str, Any]:
    """Run the resolve_only probe so require_signed_transfer_values passes."""
    body = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "chain_id": CHAIN,
        "verified": True,
        "resolve_only": True,
    }
    return bounty.verify_bounty(Mock(), bounty_id, _signed_operator_body(body))["resolved"]


def _payout_ready_body(rpc_db, bounty_id: str, submission_id: str, verdict: Any) -> dict[str, Any]:
    """A fully-signed verify body whose transfer values match the resolution —
    isolating the verdict type as the only variable."""
    fields: dict[str, Any] = {"verified": verdict}
    if verdict is True:
        resolved = _resolve_values(rpc_db, bounty_id, submission_id)
        fields["to"] = resolved["to"]
        fields["amount"] = resolved["amount"]
    return fields


def _clear_setup_queues(rpc_db) -> None:
    """Deploy legitimately queues the BOUNTY_LOCK; the pins care only about
    what the VERIFY call queues."""
    _, queued, _ = rpc_db
    queued.clear()


def _submission_status(engine, submission_id: str) -> str | None:
    with Session(engine) as session:
        row = session.exec(
            select(BountySubmissionRecord).where(
                BountySubmissionRecord.chain_id == CHAIN,
                BountySubmissionRecord.submission_id == submission_id,
            )
        ).first()
        return row.status if row else None


def test_string_false_is_not_an_approval(rpc_db):
    """The audit scenario: the operator signs a rejection but the client
    stringified the boolean — pre-fix the truthy string APPROVES and queues
    the payout; post-fix the request is a 400 and nothing moves."""
    engine, queued, _ = rpc_db
    _deploy(rpc_db, "bounty-sf")
    _submit(rpc_db, "bounty-sf", "sub-1")
    _clear_setup_queues(rpc_db)

    with pytest.raises(HTTPException) as exc:
        _verify_raw("bounty-sf", "sub-1", {"verified": "false"})
    assert exc.value.status_code == 400
    assert not queued, "a string verdict queued a payout"
    assert _submission_status(engine, "sub-1") != "verified"


def test_string_true_is_rejected_not_coerced(rpc_db):
    engine, queued, _ = rpc_db
    _deploy(rpc_db, "bounty-st")
    _submit(rpc_db, "bounty-st", "sub-1")
    _clear_setup_queues(rpc_db)

    with pytest.raises(HTTPException) as exc:
        _verify_raw("bounty-st", "sub-1", {"verified": "true"})
    assert exc.value.status_code == 400
    assert not queued


def test_int_verdicts_are_rejected(rpc_db):
    engine, queued, _ = rpc_db
    _deploy(rpc_db, "bounty-int")
    _submit(rpc_db, "bounty-int", "sub-1")
    _clear_setup_queues(rpc_db)

    for verdict in (1, 0):
        with pytest.raises(HTTPException) as exc:
            _verify_raw("bounty-int", "sub-1", {"verified": verdict})
        assert exc.value.status_code == 400, f"int verdict {verdict} was not refused"
    assert not queued


def test_missing_verified_key_is_an_error_not_a_rejection(rpc_db):
    """A missing verdict must fail loud — silently defaulting to rejection
    is the same guesswork in the other direction."""
    engine, _, _ = rpc_db
    _deploy(rpc_db, "bounty-miss")
    _submit(rpc_db, "bounty-miss", "sub-1")
    _clear_setup_queues(rpc_db)

    with pytest.raises(HTTPException) as exc:
        _verify_raw("bounty-miss", "sub-1", {})
    assert exc.value.status_code == 400
    assert _submission_status(engine, "sub-1") != "rejected"


def test_bool_true_still_pays_out(rpc_db):
    engine, queued, _ = rpc_db
    _deploy(rpc_db, "bounty-ok")
    _submit(rpc_db, "bounty-ok", "sub-1")
    _clear_setup_queues(rpc_db)

    fields = _payout_ready_body(rpc_db, "bounty-ok", "sub-1", True)
    result = _verify_raw("bounty-ok", "sub-1", fields)
    assert result["success"] is True
    assert len(queued) == 1
    assert _submission_status(engine, "sub-1") == "verified"


def test_bool_false_still_rejects(rpc_db):
    engine, queued, _ = rpc_db
    _deploy(rpc_db, "bounty-no")
    _submit(rpc_db, "bounty-no", "sub-1")
    _clear_setup_queues(rpc_db)

    result = _verify_raw("bounty-no", "sub-1", {"verified": False})
    assert result["success"] is True
    assert not queued
    assert _submission_status(engine, "sub-1") == "rejected"
