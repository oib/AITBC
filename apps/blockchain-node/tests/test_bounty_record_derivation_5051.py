"""#5051 pins — AUDIT-BN-BOUNTY-RECORD-NODE-LOCAL-1.

``BountyContract`` rows are written only by the RPC node that handled the
deploy; the BOUNTY_LOCK replicates, the record does not. On every other
node submit/verify/expire answer 404, and a deploy of the same id finds
no row and queues a SECOND BOUNTY_LOCK — a double-lock of real money
(live recon 2026-12-22: 14 of 31 sealed locks have no record on hub;
no second lock has happened only because ids happened to be distinct).

The fix follows the #719 precedent: sealed history is authoritative.
When no local record exists, the bounty is derived from replicated
BOUNTY_* transactions — lock sender is the creator, payload carries the
deadline, outflow derives remaining — and materialized locally so all
write paths proceed unchanged; a deploy whose id already carries a
sealed lock can never queue a second one.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine, select
from sqlmodel.pool import StaticPool

from aitbc_chain.base_models import BountyContract, Transaction, _to_ait_address
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account
from aitbc_chain.rpc import bounty

CHAIN = "test"

USER_KEY = keys.PrivateKey(b"\x11" * 32)
USER = USER_KEY.public_key.to_checksum_address()
OTHER_KEY = keys.PrivateKey(b"\x22" * 32)
OTHER = OTHER_KEY.public_key.to_checksum_address()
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
    """Route bounty.session_scope at the test engine, arm v17, and stub the
    mempool queue so no real transaction is emitted — queued kwargs record."""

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


def _seed_creator(engine, balance: int = 10**9, address: str = USER) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(address), balance=balance, nonce=0))
        session.commit()


def _seed_sealed_lock(
    engine, bounty_id: str, *, creator: str = USER, amount: int = 100, deadline: int | None = None, height: int = 1
) -> None:
    """A sealed BOUNTY_LOCK with NO local BountyContract record — the state of
    every node except the one that handled the original deploy."""
    payload: dict[str, Any] = {"bounty_id": bounty_id}
    if deadline is not None:
        payload["deadline_height"] = deadline
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + keccak((bounty_id + str(creator)).encode()).hex()[:64],
                block_height=height,
                sender=_to_ait_address(creator),
                recipient=bounty.bounty_escrow_address(),
                value=amount,
                type="BOUNTY_LOCK",
                status="confirmed",
                payload=payload,
            )
        )
        session.commit()


def _seed_sealed_outflow(engine, bounty_id: str, tx_type: str, *, amount: int, recipient: str, height: int = 2) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + keccak((bounty_id + tx_type).encode()).hex()[:64],
                block_height=height,
                sender=bounty.bounty_escrow_address(),
                recipient=_to_ait_address(recipient),
                value=amount,
                type=tx_type,
                status="confirmed",
                payload={"bounty_id": bounty_id, "submission_id": "sub-1"}
                if tx_type == "BOUNTY_PAYOUT"
                else {"bounty_id": bounty_id},
            )
        )
        session.commit()


def _deploy(bounty_id: str, *, amount: int = 100, creator: str = USER) -> dict[str, Any]:
    body = {"bounty_id": bounty_id, "user_address": creator, "reward_amount": amount, "chain_id": CHAIN}
    return bounty.deploy_bounty(Mock(), _signed_operator_body(body))


def _submit(bounty_id: str, submission_id: str) -> dict[str, Any]:
    body = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "user_address": SUBMITTER,
        "chain_id": CHAIN,
    }
    return bounty.submit_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _verify(bounty_id: str, submission_id: str, *, verified: bool = True) -> dict[str, Any]:
    body = {
        "bounty_id": bounty_id,
        "submission_id": submission_id,
        "verified": verified,
        "chain_id": CHAIN,
    }
    return bounty.verify_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _expire(bounty_id: str, *, user: str = USER) -> dict[str, Any]:
    body = {"bounty_id": bounty_id, "user_address": user, "chain_id": CHAIN}
    return bounty.expire_bounty(Mock(), bounty_id, _signed_operator_body(body))


def _bounty_row(engine, bounty_id: str) -> BountyContract | None:
    with Session(engine) as session:
        return session.exec(
            select(BountyContract).where(BountyContract.chain_id == CHAIN, BountyContract.bounty_id == bounty_id)
        ).first()


def _locks_queued(queued: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [q for q in queued if q.get("tx_type") == "BOUNTY_LOCK"]


# --- the double-lock prevention (the audit's core defect) ---


def test_deploy_recordless_sealed_lock_never_queues_second_lock(rpc_db):
    """The audit's exact defect: another node's deploy is invisible locally,
    so re-deploying the same id queues a second lock over the first."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-1", creator=USER, amount=100)
    result = _deploy("b-1", amount=100)
    assert result.get("success") is True, result
    assert _locks_queued(queued) == [], f"a second BOUNTY_LOCK was queued: {_locks_queued(queued)}"


def test_deploy_recordless_sealed_lock_materializes_record(rpc_db):
    """The touch self-heals the node-local record from chain truth."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-2", creator=USER, amount=100, deadline=None)
    _deploy("b-2", amount=100)
    assert _locks_queued(queued) == [], "the materialization path queued a fresh lock"
    row = _bounty_row(engine, "b-2")
    assert row is not None, "no local record materialized"
    assert row.creator_address == _to_ait_address(USER)
    assert row.reward_amount == 100
    assert row.remaining_amount == 100
    assert row.status == "active"


def test_deploy_recordless_different_creator_refused(rpc_db):
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_creator(engine, address=OTHER)
    _seed_sealed_lock(engine, "b-3", creator=USER, amount=100)
    with pytest.raises(Exception) as exc:
        _deploy("b-3", amount=100, creator=OTHER)
    assert "409" in str(exc.value) or "different terms" in str(exc.value).lower(), exc.value
    assert _locks_queued(queued) == []


def test_deploy_recordless_different_amount_refused(rpc_db):
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-4", creator=USER, amount=100)
    with pytest.raises(Exception) as exc:
        _deploy("b-4", amount=200)
    assert "409" in str(exc.value) or "different terms" in str(exc.value).lower(), exc.value
    assert _locks_queued(queued) == []


# --- the 404 blindness lifts on the recordless node ---


def test_submit_recordless_bounty_accepted(rpc_db):
    """submit on a node that never saw the deploy must not 404."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-5", creator=USER, amount=100)
    result = _submit("b-5", "sub-1")
    assert result.get("success") is True, result


def test_expire_recordless_bounty_refunds_once(rpc_db):
    """expire on the recordless node refunds exactly the chain-derived
    remaining amount, creator-gated, exactly one BOUNTY_REFUND."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-6", creator=USER, amount=100)
    result = _expire("b-6")
    assert result.get("success") is True, result
    assert result.get("refunded") == 100, result
    refunds = [q for q in queued if q.get("tx_type") == "BOUNTY_REFUND"]
    assert len(refunds) == 1, refunds
    assert refunds[0]["amount"] == 100
    assert refunds[0]["recipient"] == _to_ait_address(USER)


def test_expire_recordless_wrong_creator_forbidden(rpc_db):
    """The derived creator still gates — the lock sender IS the bounty owner."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_creator(engine, address=OTHER)
    _seed_sealed_lock(engine, "b-7", creator=USER, amount=100)
    with pytest.raises(Exception) as exc:
        _expire("b-7", user=OTHER)
    assert "403" in str(exc.value), exc.value
    assert [q for q in queued if q.get("tx_type") == "BOUNTY_REFUND"] == []


def test_verify_recordless_completed_bounty_idempotent_no_double_payout(rpc_db):
    """A sealed payout derives the completed status: verify answers the
    idempotent branch instead of paying again."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-8", creator=USER, amount=100)
    _seed_sealed_outflow(engine, "b-8", "BOUNTY_PAYOUT", amount=100, recipient=SUBMITTER)
    result = _verify("b-8", "sub-1")
    assert result.get("success") is True, result
    payouts = [q for q in queued if q.get("tx_type") == "BOUNTY_PAYOUT"]
    assert payouts == [], f"a second payout was queued: {payouts}"


def test_expire_recordless_deadline_enforced_from_lock_payload(rpc_db):
    """The deadline rides the sealed lock payload — a recordless node must
    enforce it exactly as the deploying node would."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-9", creator=USER, amount=100, deadline=999999)
    with pytest.raises(Exception) as exc:
        _expire("b-9")
    assert "409" in str(exc.value) or "deadline" in str(exc.value).lower(), exc.value
    assert [q for q in queued if q.get("tx_type") == "BOUNTY_REFUND"] == []


def test_full_cross_node_lifecycle_recovered(rpc_db):
    """The operational point of the row: a bounty deployed on node1 (here a
    bare sealed lock) can be submitted, verified and paid out entirely on a
    node that never saw the deploy — the live fleet's 14 hub-invisible
    locks become manageable everywhere."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    _seed_sealed_lock(engine, "b-life", creator=USER, amount=100)
    sub = _submit("b-life", "sub-life")
    assert sub.get("success") is True, sub
    result = _verify("b-life", "sub-life")
    assert result.get("success") is True, result
    payouts = [q for q in queued if q.get("tx_type") == "BOUNTY_PAYOUT"]
    assert len(payouts) == 1, payouts
    assert payouts[0]["recipient"] == SUBMITTER
    assert payouts[0]["amount"] == 100
    row = _bounty_row(engine, "b-life")
    assert row is not None and row.status == "completed", row.status if row else "no row"


# --- controls: legacy paths byte-identical ---


def test_nonexistent_bounty_deploys_fresh_and_queues_lock(rpc_db):
    """No record and no sealed lock — a genuinely fresh deploy is unchanged."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    result = _deploy("b-fresh", amount=100)
    assert result.get("success") is True, result
    assert len(_locks_queued(queued)) == 1


def test_nonexistent_bounty_submit_still_404(rpc_db):
    engine, queued, _ = rpc_db
    with pytest.raises(Exception) as exc:
        _submit("b-none", "sub-x")
    assert "404" in str(exc.value), exc.value


def test_local_record_deploy_idempotent_unchanged(rpc_db):
    """Control: the legacy local-record path is byte-identical — deploy,
    seal the lock, re-deploy idempotent, no heal re-queue (#2637 semantics:
    an idempotent retry over an UNSEALED lock re-queues deliberately, so
    this control seals the first lock before retrying)."""
    engine, queued, _ = rpc_db
    _seed_creator(engine)
    first = _deploy("b-local", amount=100)
    assert first.get("success") is True
    assert len(_locks_queued(queued)) == 1
    _seed_sealed_lock(engine, "b-local", creator=USER, amount=100)
    again = _deploy("b-local", amount=100)
    assert again.get("success") is True
    assert again.get("idempotent") is True
    assert len(_locks_queued(queued)) == 1, "heal re-queued over a sealed lock"
