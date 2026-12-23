"""#5118 — a stranger's second PROPOSE must not replace the payload an EXECUTE
applies (AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1).

Pre-fix any account can seal a second GOVERNANCE_PROPOSE for an existing
proposal_id; the execution binding resolves newest-wins without a sender
check, so the stranger's payload is what executors end up signing — up to and
including a payload that rewrites ``governance_executors`` to the stranger.

The consensus half is a v42 gate: a re-proposal is valid only when every
sealed PROPOSE for the id carries the same sender as the new one — set
semantics, order-invariant, self-inclusion-immune, so replay can never
diverge from first apply. The deliberate same-sender amendment path
(test_adversarial_reproposal_binds_latest_sealed) is untouched: the newest
wins resolution stays; only WHO may extend the chain is gated.

Pins here drive the real validate/apply and admission paths with the rung
armed and unarmed.
"""

from __future__ import annotations

from datetime import datetime, UTC

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.config import settings
from aitbc_chain.database import chain_metadata
from aitbc_chain.models import Transaction
from aitbc_chain.state.state_transition import StateTransition

from test_governance_v13_binding import (
    CHAIN_ID,
    EXECUTOR_KEY,
    PROPOSED_PAYLOAD,
    STRANGER_KEY,
    TAMPERED_PAYLOAD,
    _make_tx,
    _seed_accounts,
    _seed_propose,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def v42_armed(monkeypatch):
    monkeypatch.setattr(settings, "state_transition_v42_height", 1)


def _propose_tx_for(
    key: str,
    chain_id: str,
    proposal_id: str,
    execution_payload: dict,
    nonce: int = 0,
) -> dict:
    payload = {"proposal_id": proposal_id, "title": "t", "execution_payload": execution_payload}
    return _make_tx(
        key,
        {
            "amount": 0,
            "value": 0,
            "fee": DEFAULT_TX_FEE_UNITS,
            "nonce": nonce,
            "type": "GOVERNANCE_PROPOSE",
            "chain_id": chain_id,
            "payload": payload,
        },
    )


def _apply_tx(session: Session, tx: dict, height: int, version: int = 42) -> tuple[bool, str]:
    st = StateTransition()
    return st.apply_transaction(
        session, CHAIN_ID, tx, "tx_h" + str(height) + tx["from"][-4:], block_version=version, block_height=height
    )


def _admission_verdict(session: Session, sender: str, payload: dict, version: int = 42) -> str | None:
    from aitbc_chain.state.admission_authority import sender_authority_error

    return sender_authority_error(
        session,
        CHAIN_ID,
        "GOVERNANCE_PROPOSE",
        sender,
        block_version=version,
        block_height=None,
        payload=payload,
        fee=DEFAULT_TX_FEE_UNITS,
    )


# ---------------------------------------------------------------- defect pins


def test_stranger_reproposal_refused_at_validation(session, v42_armed):
    """Defect: a second PROPOSE for the id from a different sender never seals."""
    _seed_accounts(session, CHAIN_ID)
    _seed_propose(session, CHAIN_ID, block_height=10)  # sender 0xab…
    tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-1", TAMPERED_PAYLOAD)
    ok, msg = _apply_tx(session, tx, 20)
    assert not ok, "the stranger's re-proposal must be refused at consensus — pre-fix it seals"
    assert "sender" in msg.lower() or "re-proposal" in msg.lower() or "reproposal" in msg.lower()


def test_stranger_reproposal_refused_at_admission(session, v42_armed, monkeypatch):
    """Defect: the door refuses exactly what apply refuses (parity pattern) —
    driven through the real ``_admission_governance_propose_gate``."""
    _seed_accounts(session, CHAIN_ID)
    _seed_propose(session, CHAIN_ID, block_height=10)
    # The admission door derives the next height from the sealed block chain —
    # a propose sealed at height 10 implies the blocks up to it exist.
    from aitbc_chain.base_models import Block

    session.add(
        Block(
            chain_id=CHAIN_ID, height=10, hash="0xblock10", parent_hash="0xblock9", timestamp=datetime.now(UTC), proposer="p"
        )
    )
    session.commit()
    tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-1", TAMPERED_PAYLOAD)
    tx["tx_hash"] = "tx_admission_stranger"
    from aitbc_chain.rpc.transactions import _admission_governance_propose_gate

    raised = None
    try:
        _admission_governance_propose_gate(session, CHAIN_ID, tx, "GOVERNANCE_PROPOSE")
    except ValueError as exc:
        raised = str(exc)
    assert raised is not None, "mempool admission must refuse the stranger's re-proposal — pre-fix it enters the pool"
    assert "sender" in raised.lower() or "re-proposal" in raised.lower()


def test_stranger_reproposal_same_block_refused(session, v42_armed):
    """Defect, intra-block: the gate sees same-block predecessors in the
    sequential apply path — a stranger can not even pair their re-proposal
    into the block carrying the original."""
    _seed_accounts(session, CHAIN_ID)
    # The original propose applies first inside the block, then the stranger's
    # validates with the original's row visible at the same height.
    original = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-sb", PROPOSED_PAYLOAD)
    ok, msg = _apply_tx(session, original, 30)
    assert ok, msg
    # Mirror the import loop: the row is written per-tx right after apply and
    # explicitly flushed at v24+ so later same-block applies see it (the
    # importer's own comment calls out exactly this visibility).
    from aitbc.crypto.crypto import derive_ethereum_address

    session.add(
        Transaction(
            chain_id=CHAIN_ID,
            tx_hash="tx_prop_sb_original",
            block_height=30,
            sender=derive_ethereum_address(EXECUTOR_KEY),
            recipient=derive_ethereum_address(EXECUTOR_KEY),
            payload=original["payload"],
            nonce=0,
            value=0,
            fee=DEFAULT_TX_FEE_UNITS,
            type="GOVERNANCE_PROPOSE",
            status="confirmed",
        )
    )
    session.flush()
    stranger = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-sb", TAMPERED_PAYLOAD)
    ok2, msg2 = _apply_tx(session, stranger, 30)
    assert not ok2, "same-block stranger re-proposal must be refused — pre-fix the newest-wins resolution picks it up"


def test_failed_and_rejected_rows_never_gate(session, v42_armed):
    """Recovery semantics: a pre-rung failed/rejected stranger row records a
    no-effect event — it must NOT freeze the proposal. The original sender's
    amendment stays valid so a poisoned resolution can heal: the newer row
    wins the newest-wins resolution and the id recovers."""
    _seed_accounts(session, CHAIN_ID)
    # A pre-rung stranger row that landed failed (in-block apply failure) —
    # carries the height but no effect.
    for status in ("failed", "rejected"):
        session.add(
            Transaction(
                chain_id=CHAIN_ID,
                tx_hash=f"tx_stranger_{status}",
                block_height=None if status == "rejected" else 12,
                sender="0x" + "cd" * 20,
                recipient="0x" + "cd" * 20,
                payload={"proposal_id": "prop-heal", "execution_payload": TAMPERED_PAYLOAD},
                nonce=0,
                value=0,
                fee=DEFAULT_TX_FEE_UNITS,
                type="GOVERNANCE_PROPOSE",
                status=status,
            )
        )
    session.commit()
    amendment = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-heal", PROPOSED_PAYLOAD)
    ok, msg = _apply_tx(session, amendment, 20)
    assert ok, f"no-effect rows must never gate — the recovery path stays open: {msg}"


def test_revalidation_with_full_visibility_is_stable(session, v42_armed):
    """Replay-safety: revalidating a propose while the whole amendment chain
    (including same-block successors) is already flushed gives the same
    verdict as first apply — the sender-set formulation is indifferent to
    successor visibility because every legitimate row carries one sender."""
    _seed_accounts(session, CHAIN_ID)
    original = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-rev", PROPOSED_PAYLOAD)
    ok, msg = _apply_tx(session, original, 30)
    assert ok, msg
    from aitbc.crypto.crypto import derive_ethereum_address

    executor = derive_ethereum_address(EXECUTOR_KEY)
    # Write both rows as the import loop would after the whole block applied.
    for idx, payload in enumerate((PROPOSED_PAYLOAD, TAMPERED_PAYLOAD)):
        session.add(
            Transaction(
                chain_id=CHAIN_ID,
                tx_hash=f"tx_prop_rev_{idx}",
                block_height=30,
                sender=executor,
                recipient=executor,
                payload={"proposal_id": "prop-rev", "title": "t", "execution_payload": payload},
                nonce=idx,
                value=0,
                fee=DEFAULT_TX_FEE_UNITS,
                type="GOVERNANCE_PROPOSE",
                status="confirmed",
            )
        )
    session.flush()
    # Revalidate the ORIGINAL with the successor row fully visible — passes,
    # exactly as it did at first apply when no rows existed yet. The nonce is
    # bumped to the live account nonce exactly as the importer's
    # ``_sync_sequential_tx_fields`` override does in replay — the gate
    # verdict, not the nonce rule, is what this pin isolates.
    revalidated = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-rev", PROPOSED_PAYLOAD, nonce=1)
    ok2, msg2 = _apply_tx(session, revalidated, 30)
    assert ok2, f"revalidation under full visibility must be stable: {msg2}"


def test_stranger_reproposal_string_payload_still_refused(session, v42_armed):
    """Defect, encoding-independence: a re-proposal whose payload arrives as a
    JSON string rather than a decoded dict must not slip past the gate — the
    decode mirrors the v13 binding exactly, so no encoding bypass exists."""
    import json as _json

    _seed_accounts(session, CHAIN_ID)
    _seed_propose(session, CHAIN_ID, block_height=10)
    tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-1", TAMPERED_PAYLOAD)
    # Re-sign with the payload encoded as a string — the signature commits to
    # the fields as carried.
    tx["payload"] = _json.dumps(tx["payload"], sort_keys=True)
    tx = _make_tx(STRANGER_KEY, {k: v for k, v in tx.items() if k != "signature"})
    ok, msg = _apply_tx(session, tx, 20)
    assert not ok, "string-encoded stranger re-proposal must be refused exactly like a dict-carried one"
    # admission parity for the same encoding — the door derives its height
    # from the sealed block chain, so the blocks up to the propose must exist
    from aitbc_chain.base_models import Block

    session.add(
        Block(
            chain_id=CHAIN_ID, height=10, hash="0xblock10s", parent_hash="0xblock9s", timestamp=datetime.now(UTC), proposer="p"
        )
    )
    session.commit()
    tx2 = _make_tx(STRANGER_KEY, {k: v for k, v in tx.items() if k != "signature"})
    tx2["tx_hash"] = "tx_admission_stranger_str"
    from aitbc_chain.rpc.transactions import _admission_governance_propose_gate

    raised = None
    try:
        _admission_governance_propose_gate(session, CHAIN_ID, tx2, "GOVERNANCE_PROPOSE")
    except ValueError as exc:
        raised = str(exc)
    assert raised is not None, "admission must refuse the string-encoded re-proposal too"


# ---------------------------------------------------------------- control pins


def test_same_sender_amendment_allowed(session, v42_armed):
    """Control: the deliberate amendment feature survives — the original
    proposer may re-propose their own id, newest-wins resolution unchanged."""
    _seed_accounts(session, CHAIN_ID)
    original = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-amend", PROPOSED_PAYLOAD)
    ok, msg = _apply_tx(session, original, 30)
    assert ok, msg
    amendment = _propose_tx_for(EXECUTOR_KEY, CHAIN_ID, "prop-amend", TAMPERED_PAYLOAD, nonce=1)
    ok2, msg2 = _apply_tx(session, amendment, 40)
    assert ok2, f"same-sender amendment must stay valid — the deliberate feature: {msg2}"


def test_first_propose_always_allowed(session, v42_armed):
    """Control: no existing rows — any sender proposes freely."""
    _seed_accounts(session, CHAIN_ID)
    tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-fresh", PROPOSED_PAYLOAD)
    ok, msg = _apply_tx(session, tx, 30)
    assert ok, msg


def test_gate_inert_below_v42(session, monkeypatch):
    """Control, dormancy: below the rung the pre-fix behaviour is byte-identical —
    a stranger re-proposal still seals (the attack the operator accepts until activation)."""
    monkeypatch.setattr(settings, "state_transition_v42_height", None)
    _seed_accounts(session, CHAIN_ID)
    _seed_propose(session, CHAIN_ID, block_height=10)
    tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-1", TAMPERED_PAYLOAD)
    ok, _ = _apply_tx(session, tx, 20, version=41)
    assert ok, "below v42 the gate must be inert — byte-identical pre-fix behaviour"


def test_cross_chain_isolation(session, v42_armed):
    """Control: a propose on chain X never gates a same-id propose on chain Y."""
    _seed_accounts(session, CHAIN_ID)
    _seed_propose(session, CHAIN_ID, block_height=10)  # 0xab… on CHAIN_ID
    other_chain_tx = _propose_tx_for(STRANGER_KEY, CHAIN_ID, "prop-1", TAMPERED_PAYLOAD)
    # Admission on a different chain id — the seeded row must not fire.
    from aitbc_chain.state.admission_authority import sender_authority_error

    error = sender_authority_error(
        session,
        "ait-other-chain",
        "GOVERNANCE_PROPOSE",
        other_chain_tx["from"],
        block_version=42,
        block_height=None,
        payload=other_chain_tx["payload"],
        fee=DEFAULT_TX_FEE_UNITS,
    )
    assert error is None, "chain isolation: the foreign-chain row must not gate"


def test_v42_height_defaults_dormant():
    """Control: the rung ships dormant — no fleet activation without an operator pin."""
    assert getattr(settings, "state_transition_v42_height", None) is None
