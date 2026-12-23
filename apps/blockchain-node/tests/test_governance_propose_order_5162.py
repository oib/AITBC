"""#5162 — two PROPOSEs for one id sealed in the same block must resolve to the
same payload on every node (AUDIT-BN-PROPOSE-SAME-BLOCK-ORDER-1).

The execution binding (``_sealed_propose_execution_payload``) orders candidate
rows by ``block_height DESC`` alone and takes the first. Within one height
nothing orders the rows, so which payload an EXECUTE must carry depends on
physical insertion order — and insertion order is not canonical across nodes
(a transaction first rejected on one node and sealed later inserts in a
different position there). Two nodes can disagree about the same EXECUTE's
validity — a silent fork surface.

The fix is the tie-break, not the refusal: the resolution order becomes
``block_height DESC, nonce DESC, tx_hash DESC`` behind the v45 rung. Within one
sender the in-block application order is ascending nonce order, so
highest-nonce-first is exactly "the sender's last sealed intent wins";
``tx_hash`` (unique per chain) closes totality for nonce-collision edges. The
RPC route shares the resolver so the informational answer never disagrees
with validation.

Every pin drives the public-stable surfaces (``_governance_binding_error``,
``StateTransition.apply_transaction``, the RPC route) whose signatures carry
``block_version`` already — pre-fix the version argument simply does nothing,
so the decisive split is assertion-clean rather than TypeError noise. The
same-block duplicated-id shape cannot be produced organically (the pool gate
and the sender rule both stand in the way), so rows are written directly into
the store exactly as the auditor did — whitebox, disclosed in evidence.
"""

from __future__ import annotations

import inspect

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.config import settings
from aitbc_chain.database import chain_metadata
from aitbc_chain.models import Transaction
from aitbc_chain.state.state_transition import StateTransition

from test_governance_v13_binding import (
    CHAIN_ID,
    EXECUTOR_KEY,
    _execute_tx,
    _seed_accounts,
    _seed_executor_gate,
)

PROPOSER = "0x" + "ab" * 20

PAYLOAD_A = {"action": "parameter_change", "parameter": "some_param", "value": "payload-a"}
PAYLOAD_B = {"action": "parameter_change", "parameter": "some_param", "value": "payload-b"}

PROPOSE_HEIGHT = 10
EXECUTE_HEIGHT = 50


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _propose_row(
    proposal_id: str,
    payload_value: dict,
    *,
    nonce: int,
    tx_hash: str,
    block_height: int = PROPOSE_HEIGHT,
) -> Transaction:
    """One sealed GOVERNANCE_PROPOSE row with explicit nonce/hash — the knobs
    the ordering rule reads."""
    return Transaction(
        chain_id=CHAIN_ID,
        tx_hash=tx_hash,
        block_height=block_height,
        sender=PROPOSER,
        recipient=PROPOSER,
        payload={"proposal_id": proposal_id, "title": "t", "proposer": PROPOSER, "execution_payload": payload_value},
        nonce=nonce,
        value=0,
        fee=DEFAULT_TX_FEE_UNITS,
        type="GOVERNANCE_PROPOSE",
        status="sealed",
    )


def _seed_pair(session: Session, first: Transaction, second: Transaction) -> None:
    """Insert two rows in the given order — the physical-order dimension the
    defect keys on."""
    session.add(first)
    session.commit()
    session.add(second)
    session.commit()


def _execute_verdict(
    session: Session, execution_payload: dict, *, block_version: int, block_height: int = EXECUTE_HEIGHT
) -> str | None:
    """The v13 execute-binding verdict for an EXECUTE carrying ``execution_payload``
    — ``None`` means the EXECUTE is valid, i.e. it carries what resolution says
    it must carry."""
    from aitbc_chain.state.state_transition import _governance_binding_error

    return _governance_binding_error(
        session,
        CHAIN_ID,
        "GOVERNANCE_EXECUTE",
        {"proposal_id": "prop-ord", "execution_payload": execution_payload},
        block_version=block_version,
        block_height=block_height,
    )


def _canonical_pair(session: Session, order: str) -> None:
    """Seed the audit matrix: payload A at nonce 3, payload B at nonce 7, same
    id/height/sender — in the insertion order named by ``order``."""
    row_a = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "aa" * 32)
    row_b = _propose_row("prop-ord", PAYLOAD_B, nonce=7, tx_hash="0x" + "bb" * 32)
    if order == "ab":
        _seed_pair(session, row_a, row_b)
    else:
        _seed_pair(session, row_b, row_a)


# ---------------------------------------------------------------- defect pins
# Each fails pre-fix and passes post-fix (the decisive split); controls below
# pass on both sides.


def test_execute_validity_is_insertion_order_independent_ab(session):
    """Core defect, insertion order A-then-B: the EXECUTE carrying the
    canonically-resolved payload (highest nonce = B) must be valid.

    Pre-fix this order passes by accident: the sqlite plan resolves same-height
    ties last-inserted-first (a backward scan artifact, measured on the fleet
    sqlite — the auditor's order-dependence, direction pinned whitebox), and B
    is the last inserted here. The pin's content is the pair: BOTH orders must
    answer the same, and the mirror order fails pre-fix."""
    _seed_accounts(session, CHAIN_ID)
    _canonical_pair(session, "ab")
    verdict = _execute_verdict(session, PAYLOAD_B, block_version=45)
    assert verdict is None, f"the canonical EXECUTE must validate under insertion order AB — got: {verdict}"


def test_execute_validity_is_insertion_order_independent_ba(session):
    """The mirror order must answer the same: canonical resolution does not
    depend on which row physically inserted first. Pre-fix this order resolves
    A (the last-inserted row wins the tie), so the EXECUTE carrying B is a
    payload mismatch — the pin fails decisively."""
    _seed_accounts(session, CHAIN_ID)
    _canonical_pair(session, "ba")
    verdict = _execute_verdict(session, PAYLOAD_B, block_version=45)
    assert verdict is None, f"the canonical EXECUTE must validate under insertion order BA — got: {verdict}"


def test_resolution_prefers_highest_nonce_in_unfavorable_order(session):
    """Highest-nonce-first is the semantic rule: the sender's last sealed
    intent wins. Seeded adversarially on both axes: insertion order whose
    physical resolution is the LOW nonce (B first, A second — last-inserted A
    wins the pre-fix tie), AND the high-nonce row carrying the LOW hash — so a
    resolver ordering by hash alone (the nonce term dropped) answers A where
    the correct rule answers B. The pin is decisive against both the defect
    and the nonce-term mutation."""
    _seed_accounts(session, CHAIN_ID)
    row_b = _propose_row("prop-ord", PAYLOAD_B, nonce=7, tx_hash="0x" + "11" * 32)
    row_a = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "ff" * 32)
    _seed_pair(session, row_b, row_a)
    # The EXECUTE carrying the LOW-nonce payload must be REFUSED post-fix —
    # resolution never returns A in either insertion order.
    verdict = _execute_verdict(session, PAYLOAD_A, block_version=45)
    assert verdict is not None and "does not match" in verdict, (
        "the superseded payload must not bind post-fix — resolution must prefer the highest nonce"
    )


def test_tx_hash_closes_totality_for_nonce_collisions(session):
    """Same id/height/sender AND same nonce — a shape only writable whitebox —
    must still resolve deterministically: highest tx_hash wins. Seeded so the
    physical-first row is the LOW hash, failing pre-fix."""
    _seed_accounts(session, CHAIN_ID)
    low = _propose_row("prop-ord", PAYLOAD_A, nonce=5, tx_hash="0x" + "11" * 32)
    high = _propose_row("prop-ord", PAYLOAD_B, nonce=5, tx_hash="0x" + "ff" * 32)
    # high inserted first so the last-inserted LOW hash wins the pre-fix tie —
    # the pin fails decisively.
    _seed_pair(session, high, low)
    verdict = _execute_verdict(session, PAYLOAD_B, block_version=45)
    assert verdict is None, f"the highest-hash payload must bind under a nonce collision — got: {verdict}"


def test_apply_path_executes_the_canonical_payload(session):
    """The apply half of the binding: at/above v13 the EXECUTE applies the
    stored payload resolution, so the parameter that lands must be the
    canonical one — seeded so pre-fix resolution returns A, the EXECUTE
    carrying B never validates, and the pin fails decisively."""
    _seed_executor_gate(session, CHAIN_ID)
    _canonical_pair(session, "ba")
    tx = _execute_tx(EXECUTOR_KEY, CHAIN_ID, proposal_id="prop-ord", execution_payload=PAYLOAD_B, nonce=0)
    st = StateTransition()
    ok, msg = st.apply_transaction(session, CHAIN_ID, tx, "tx_exec_apply", block_version=45, block_height=EXECUTE_HEIGHT)
    assert ok, f"the canonical EXECUTE must apply — got: {msg}"
    from aitbc_chain.base_models import ChainParameter

    param = session.exec(
        select(ChainParameter).where(ChainParameter.chain_id == CHAIN_ID, ChainParameter.parameter == "some_param")
    ).first()
    assert param is not None and param.value == "payload-b", (
        f"the applied parameter must be the canonical payload's value — got: {param.value if param else None}"
    )


# ------------------------------------------------------- RPC route defect pin


@pytest.fixture
def wired_rpc(monkeypatch):
    """Wire the RPC route's session scope to a fresh in-memory chain — the
    test_rpc_governance_proposal pattern."""
    engine = create_engine("sqlite://")
    chain_metadata.create_all(engine)

    from contextlib import contextmanager

    import aitbc_chain.rpc.transactions as transactions_module

    @contextmanager
    def _session_scope(*_args, **_kwargs):
        with Session(engine) as open_session:
            yield open_session

    from aitbc_chain.rpc import utils as rpc_utils

    monkeypatch.setattr(transactions_module, "session_scope", _session_scope)
    monkeypatch.setattr(rpc_utils.settings, "chain_id", CHAIN_ID)
    return transactions_module, engine


async def _rpc_show(module, proposal_id: str):
    result = module.get_sealed_governance_proposal.__wrapped__(None, proposal_id, CHAIN_ID)
    return await result if inspect.isawaitable(result) else result


@pytest.mark.asyncio
async def test_rpc_resolution_is_insertion_order_independent(wired_rpc, monkeypatch):
    """The RPC half of the done-when: both insertion orders must answer the
    same execution_payload. Pre-fix the answer follows the physical order —
    one of the two seeded sessions disagrees."""
    module, engine = wired_rpc
    monkeypatch.setattr(settings, "state_transition_v45_height", 1, raising=False)

    def seed(order: str) -> None:
        row_a = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "aa" * 32)
        row_b = _propose_row("prop-ord", PAYLOAD_B, nonce=7, tx_hash="0x" + "bb" * 32)
        with Session(engine) as s:
            first, second = (row_a, row_b) if order == "ab" else (row_b, row_a)
            s.add(first)
            s.commit()
            s.add(second)
            s.commit()

    seed("ab")
    answer_ab = (await _rpc_show(module, "prop-ord"))["payload"]["execution_payload"]
    # Re-seed a fresh chain in the mirror order: wipe the rows and insert BA.
    with Session(engine) as s:
        for row in s.exec(select(Transaction)).all():
            s.delete(row)
        s.commit()
    seed("ba")
    answer_ba = (await _rpc_show(module, "prop-ord"))["payload"]["execution_payload"]
    assert answer_ab == answer_ba == PAYLOAD_B, (
        f"the RPC resolution must not depend on insertion order — ab={answer_ab}, ba={answer_ba}"
    )


# ------------------------------------------------------------------- controls
# Pass both pre- and post-fix: they pin what must NOT change.


def test_single_propose_resolution_unchanged(session):
    """Height-agnostic control: a lone PROPOSE resolves exactly as before, in
    every version."""
    _seed_accounts(session, CHAIN_ID)
    row = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "aa" * 32)
    session.add(row)
    session.commit()
    assert _execute_verdict(session, PAYLOAD_A, block_version=45) is None
    assert _execute_verdict(session, PAYLOAD_B, block_version=45) is not None


def test_latest_height_still_wins_across_heights(session):
    """The height term dominates the tie-break: a LATER-height propose with a
    LOWER nonce still wins over an earlier-height higher-nonce one — the
    tie-break only binds within one height."""
    _seed_accounts(session, CHAIN_ID)
    older = _propose_row("prop-ord", PAYLOAD_B, nonce=7, tx_hash="0x" + "bb" * 32, block_height=8)
    newer = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "aa" * 32, block_height=12)
    _seed_pair(session, older, newer)
    assert _execute_verdict(session, PAYLOAD_A, block_version=45) is None, (
        "the latest-height propose must keep winning — the tie-break never reaches across heights"
    )


def test_pre_rung_resolution_keeps_legacy_physical_order(session):
    """Byte-identical legacy below the rung: with v45 unarmed the resolution
    follows physical insertion order exactly as the auditor measured — the
    defect shape preserved, proving the rung does not reach backwards."""
    _seed_accounts(session, CHAIN_ID)
    # Insertion order AB (B inserted last): the last-inserted row wins the
    # tie on this sqlite plan, so legacy resolution returns B — the EXECUTE
    # carrying B validates and the one carrying A does not. v45 deliberately
    # NOT armed; block_version 13 keeps the v13 binding active so the verdict
    # is meaningful. The direction is a backward-scan artifact of the fleet
    # sqlite, pinned whitebox exactly as the auditor measured it.
    _canonical_pair(session, "ab")
    assert _execute_verdict(session, PAYLOAD_B, block_version=13) is None, (
        "pre-rung legacy resolution must follow physical order (AB order resolves last-inserted B)"
    )
    assert _execute_verdict(session, PAYLOAD_A, block_version=13) is not None


def test_pre_rung_resolution_keeps_legacy_physical_order_ba(session):
    """The mirror half of the legacy pin: BA insertion (A last) resolves A
    pre-rung — the order-dependence IS the legacy behavior being preserved."""
    _seed_accounts(session, CHAIN_ID)
    _canonical_pair(session, "ba")
    assert _execute_verdict(session, PAYLOAD_A, block_version=13) is None, (
        "pre-rung legacy resolution must follow physical order (BA order resolves last-inserted A)"
    )
    assert _execute_verdict(session, PAYLOAD_B, block_version=13) is not None


def test_admission_parity_refuses_the_superseded_payload(session):
    """The door refuses exactly what validation refuses: mempool admission
    shares ``_v13_shadow_observe`` with the next-block version, so post-rung
    the canonical resolution binds there too — seeded in the order whose
    pre-fix physical resolution is the LOW nonce, making the pin decisive."""
    executor = _seed_executor_gate(session, CHAIN_ID)
    row_b = _propose_row("prop-ord", PAYLOAD_B, nonce=7, tx_hash="0x" + "11" * 32)
    row_a = _propose_row("prop-ord", PAYLOAD_A, nonce=3, tx_hash="0x" + "ff" * 32)
    _seed_pair(session, row_b, row_a)

    from aitbc_chain.state.admission_authority import sender_authority_error

    canonical = sender_authority_error(
        session,
        CHAIN_ID,
        "GOVERNANCE_EXECUTE",
        executor,
        block_version=45,
        block_height=EXECUTE_HEIGHT,
        payload={"proposal_id": "prop-ord", "execution_payload": PAYLOAD_B},
        fee=DEFAULT_TX_FEE_UNITS,
    )
    superseded = sender_authority_error(
        session,
        CHAIN_ID,
        "GOVERNANCE_EXECUTE",
        executor,
        block_version=45,
        block_height=EXECUTE_HEIGHT,
        payload={"proposal_id": "prop-ord", "execution_payload": PAYLOAD_A},
        fee=DEFAULT_TX_FEE_UNITS,
    )
    assert canonical is None, f"admission must accept the canonical EXECUTE — got: {canonical}"
    assert superseded is not None and "does not match" in superseded, (
        "admission must refuse the superseded payload exactly as validation does"
    )
