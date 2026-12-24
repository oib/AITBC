"""AUDIT-GOV-REFUSED-EXECUTE-SHOWN-EXECUTED-1 (#5252): an execution the chain
refused is reported as executed — the chain-side layer.

The handler declines executions with silent early-returns while the
transaction seals normally. Pre-fix every surface read transaction
*existence* as execution truth: the sealed-proposal endpoint's ``executed``
flag flipped on a sealed-but-declined EXECUTE, and the duplicate refusal
counted any sealed EXECUTE — so the first declined-then-sealed row poisoned
its proposal forever (every resend declined as "already executed") while
everything reported success.

Post-fix:
- ``evaluate_governance_executions`` reconstructs apply-truth from canonical
  rows, reproducing the handler's decline semantics per-height exactly —
  the one implementation the handler's v48 duplicate check and the RPC
  apply-truth read share (#5155: the surfaces must never disagree);
- the v48 rung counts only *applied* executions as duplicates, so a resend
  after a decline can actually apply once its decline condition passes;
- the endpoint's ``executed``/``execute_tx_hash``/``execute_block_height``
  reflect the applied execution, never bare existence.

Height/version discipline: v13 is armed at 1 so every test height carries
the binding; v48 is armed at 1 in post-rung tests and left unarmed in
legacy-reproduction tests; ``pin_heights_above(48)`` masks younger rungs.
"""

from __future__ import annotations

import inspect
import json

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, ChainParameter
from aitbc_chain.config import settings
from aitbc_chain.database import chain_metadata
from aitbc_chain.models import Transaction
from aitbc_chain.state.state_transition import (
    StateTransition,
    evaluate_governance_executions,
)

CHAIN_ID = "ait-test"
PROPOSER = "0x" + "ab" * 20
EXECUTOR_KEY = "0x" + "44" * 32

PARAM_PAYLOAD = {
    "action": "parameter_change",
    "parameter": "some_param",
    "value": "proposed-value",
}


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def v13_era(monkeypatch, pin_heights_above):
    """Arm v13 at height 1 and mask everything younger than v48 — tests then
    choose the era purely through ``settings.state_transition_v48_height``."""
    pin_heights_above(48)
    monkeypatch.setattr(settings, "state_transition_v13_height", 1, raising=False)
    return monkeypatch


@pytest.fixture
def post_rung(v13_era):
    v13_era.setattr(settings, "state_transition_v48_height", 1, raising=False)


@pytest.fixture
def pre_rung(v13_era):
    v13_era.setattr(settings, "state_transition_v48_height", None, raising=False)


def _propose_row(proposal_id: str, block_height: int, execution_payload: dict | None = PARAM_PAYLOAD) -> Transaction:
    payload: dict = {"proposal_id": proposal_id, "title": "t", "proposer": PROPOSER}
    if execution_payload is not None:
        payload["execution_payload"] = execution_payload
    return Transaction(
        chain_id=CHAIN_ID,
        tx_hash=f"tx_propose_{proposal_id}_{block_height}",
        block_height=block_height,
        sender=PROPOSER,
        recipient=PROPOSER,
        payload=payload,
        nonce=0,
        value=0,
        fee=DEFAULT_TX_FEE_UNITS,
        type="GOVERNANCE_PROPOSE",
        status="sealed",
    )


def _execute_row(proposal_id: str, block_height: int, *, tag: str = "", nonce: int = 0) -> Transaction:
    """One sealed GOVERNANCE_EXECUTE row — the shape the chain keeps whether
    or not the execution applied: sealing is orthogonal to the handler's
    silent decline."""
    return Transaction(
        chain_id=CHAIN_ID,
        tx_hash=f"tx_exec_{proposal_id}_{block_height}{tag}",
        block_height=block_height,
        sender=PROPOSER,
        recipient=PROPOSER,
        payload={"proposal_id": proposal_id, "execution_payload": PARAM_PAYLOAD},
        nonce=nonce,
        value=0,
        fee=DEFAULT_TX_FEE_UNITS,
        type="GOVERNANCE_EXECUTE",
        status="sealed",
    )


def _verdicts(session: Session, proposal_id: str = "prop-1") -> dict[str, bool]:
    return {row.tx_hash: applied for row, applied in evaluate_governance_executions(session, CHAIN_ID, proposal_id)}


# --- evaluation layer: the truth reconstruction itself -----------------------


def test_p1_ordering_edge_decline_then_recovery_is_the_truth(session, post_rung):
    """The core scenario: execute1 sealed before the proposal was visible in
    a strictly-earlier block (the cross-chain relay ordering edge) and
    declined at apply — yet sealed. execute2 arrives once the proposal is
    sealed-earlier. Post-rung truth: execute1 did not apply, execute2 did."""
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))  # sealed before the propose — declined at apply
    session.add(_execute_row("prop-1", 70))  # propose now strictly-earlier — applies
    session.commit()
    verdicts = _verdicts(session)
    assert verdicts["tx_exec_prop-1_50"] is False, "the ordering-edge execute sealed but never applied"
    assert verdicts["tx_exec_prop-1_70"] is True, "the recovery execute applied"


def test_p2_legacy_poison_reproduced_byte_identically(session, pre_rung):
    """Pre-rung semantics exactly as history ran them: execute1 declines the
    same way, and execute2 is *also* declined — the poison. Any sealed
    EXECUTE blocked every later one, applied or not, so the proposal was
    unexecutable forever while reporting success."""
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))
    session.add(_execute_row("prop-1", 70))
    session.commit()
    verdicts = _verdicts(session)
    assert verdicts["tx_exec_prop-1_50"] is False
    assert verdicts["tx_exec_prop-1_70"] is False, "pre-rung the first sealed row poisons every retry"


def test_p3_clean_execution_applies_control(session, post_rung):
    """Control: the ordinary path is unaffected — propose sealed-earlier,
    one execute, applies."""
    session.add(_propose_row("prop-1", 10))
    session.add(_execute_row("prop-1", 50))
    session.commit()
    assert _verdicts(session)["tx_exec_prop-1_50"] is True


def test_p4_applied_execution_still_blocks_genuine_duplicates(session, post_rung):
    """The double-execution guard survives the fix: once an execution
    applied, a second execute declines — post-rung blocks on *applied*
    truth, and an applied execution is exactly what must not repeat."""
    session.add(_propose_row("prop-1", 10))
    session.add(_execute_row("prop-1", 50))  # applied — propose strictly-earlier
    session.add(_execute_row("prop-1", 70))  # genuine duplicate — must decline
    session.commit()
    verdicts = _verdicts(session)
    assert verdicts["tx_exec_prop-1_50"] is True
    assert verdicts["tx_exec_prop-1_70"] is False, "a genuine duplicate still declines post-rung"


def test_p5_same_block_executes_never_block_each_other(session, post_rung):
    """The strict ``<`` bound reproduced exactly: two executes in one block
    are invisible to each other under either era — the duplicate guard
    never reached same-block siblings (a validation-layer concern, not the
    apply handler's)."""
    session.add(_propose_row("prop-1", 10))
    session.add(_execute_row("prop-1", 50, tag="a", nonce=0))
    session.add(_execute_row("prop-1", 50, tag="b", nonce=1))
    session.commit()
    verdicts = _verdicts(session)
    assert verdicts["tx_exec_prop-1_50a"] is True
    assert verdicts["tx_exec_prop-1_50b"] is True


def test_p6_first_sealed_execute_is_the_only_legacy_candidate(session, pre_rung):
    """Legacy composition: a clean first execute applies even pre-rung —
    the poison only ever blocks *later* rows."""
    session.add(_propose_row("prop-1", 10))
    session.add(_execute_row("prop-1", 50))
    session.commit()
    assert _verdicts(session)["tx_exec_prop-1_50"] is True


# --- handler layer: the v48 rung end-to-end -----------------------------------


def _seed_executor_gate(session: Session) -> str:
    from aitbc.crypto.crypto import derive_ethereum_address

    executor = derive_ethereum_address(EXECUTOR_KEY)
    session.add(Account(chain_id=CHAIN_ID, address=executor, balance=1_000_000, nonce=0))
    session.add(ChainParameter(chain_id=CHAIN_ID, parameter="governance_executors", value=executor))
    session.commit()
    return executor


def _sign_data(private_key: str, data: dict) -> str:
    from eth_utils import keccak
    from aitbc.crypto.crypto import sign_transaction_hash

    message = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return sign_transaction_hash("0x" + keccak(message).hex(), private_key)


def _execute_tx(proposal_id: str = "prop-1") -> dict:
    from aitbc.crypto.crypto import derive_ethereum_address

    tx = {
        "amount": 0,
        "value": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": 0,
        "type": "GOVERNANCE_EXECUTE",
        "chain_id": CHAIN_ID,
        "payload": {"proposal_id": proposal_id, "execution_payload": PARAM_PAYLOAD},
    }
    tx["from"] = derive_ethereum_address(EXECUTOR_KEY)
    tx["to"] = tx["from"]
    signable = {k: v for k, v in tx.items() if k != "signature"}
    signable.pop("value", None)
    tx["signature"] = _sign_data(EXECUTOR_KEY, signable)
    return tx


def _param_value(session: Session) -> str | None:
    row = session.exec(
        select(ChainParameter).where(ChainParameter.chain_id == CHAIN_ID, ChainParameter.parameter == "some_param")
    ).first()
    return row.value if row is not None else None


def _apply_execute(session: Session, block_version: int, block_height: int) -> tuple[bool, str]:
    st = StateTransition()
    return st.apply_transaction(
        session,
        CHAIN_ID,
        _execute_tx(),
        f"tx_exec_apply_{block_height}",
        block_version=block_version,
        block_height=block_height,
    )


def test_p7_post_rung_resend_after_decline_applies(session, post_rung):
    """The recovery the row exists for: execute1 sealed-but-declined at
    height 50 (the proposal only sealed at 60), and the resend at 70 —
    post-rung — actually applies the approved parameter change."""
    _seed_executor_gate(session)
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))
    session.commit()
    ok, msg = _apply_execute(session, 48, 70)
    assert ok, msg
    assert _param_value(session) == "proposed-value", "the resend must apply once its decline condition passed"


def test_p8_pre_rung_resend_after_decline_stays_poisoned(session, pre_rung):
    """Byte-identical legacy: the same history pre-rung keeps the poison —
    the resend declines as "already executed" and nothing applies. This is
    what stored pre-rung history replays to."""
    _seed_executor_gate(session)
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))
    session.commit()
    ok, msg = _apply_execute(session, 13, 70)
    assert not ok, "pre-rung validation refuses the resend as already-executed — the poison at the admission gate"
    assert "already executed" in msg
    assert _param_value(session) is None, "pre-rung the first sealed row poisons the resend"


def test_p9_post_rung_genuine_duplicate_never_applies(session, post_rung):
    """Control end-to-end: an execution that already applied blocks the
    second execute post-rung — the double-execution guard is intact."""
    _seed_executor_gate(session)
    session.add(_propose_row("prop-1", 10))
    session.add(_execute_row("prop-1", 50))  # applied historically — propose strictly-earlier
    session.commit()
    ok, msg = _apply_execute(session, 48, 70)
    assert not ok, "post-rung validation still refuses the genuine duplicate — the guard agrees with apply"
    assert "already executed" in msg
    assert _param_value(session) is None, "a genuine duplicate must still not apply"


def _apply_handler_directly(session: Session, block_version: int, block_height: int) -> None:
    """Drive the apply handler with validation bypassed — the shape synced
    blocks, reorgs and version-boundary landings actually take. The handler
    is the consensus backstop: validation is the admission gate, this is the
    truth."""
    # Mirror production exactly: the transaction row is flushed mid-apply
    # before the handler runs (the strict-< duplicate scans rely on it), so
    # the direct drive writes the seal row first — bypassing validation, not
    # the sealing machinery.
    tx = _execute_tx()
    session.add(
        Transaction(
            chain_id=CHAIN_ID,
            tx_hash=f"tx_exec_direct_{block_height}",
            block_height=block_height,
            sender=tx["from"],
            recipient=tx["to"],
            payload=tx["payload"],
            nonce=tx["nonce"],
            value=0,
            fee=DEFAULT_TX_FEE_UNITS,
            type="GOVERNANCE_EXECUTE",
            status="sealed",
        )
    )
    session.commit()
    st = StateTransition()
    st._handle_governance_execute(
        session,
        CHAIN_ID,
        tx,
        f"tx_exec_direct_{block_height}",
        block_height=block_height,
        block_version=block_version,
    )


def test_p9b_apply_layer_backstop_post_rung_recovers_and_guards(session, post_rung):
    """Validation-bypassing paths (synced history, version-boundary landings)
    rely on the handler alone: post-rung it executes the resend after a
    decline, and declines the genuine duplicate — the two directions in one
    pin, because the same evaluation carries both."""
    _seed_executor_gate(session)
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))  # sealed-before-propose — declined historically
    session.commit()
    _apply_handler_directly(session, 48, 70)
    assert _param_value(session) == "proposed-value", "the handler alone must execute the recovery"
    # the genuine-duplicate direction: a second execute after the applied one
    # declines — observable through the parameter history, which an applied
    # execution appends to at every height it runs
    from aitbc_chain.base_models import ChainParameterHistory

    def _history_rows() -> int:
        return len(
            session.exec(
                select(ChainParameterHistory).where(
                    ChainParameterHistory.chain_id == CHAIN_ID, ChainParameterHistory.parameter == "some_param"
                )
            ).all()
        )

    before = _history_rows()
    _apply_handler_directly(session, 48, 80)
    assert _history_rows() == before, "a genuine duplicate must not append history — it declined"


def test_p9c_apply_layer_backstop_pre_rung_poisons(session, pre_rung):
    """The legacy backstop byte-identically: bypassing validation changes
    nothing pre-rung — the handler itself declines the resend against the
    first sealed row, so synced pre-rung history replays exactly as written."""
    _seed_executor_gate(session)
    session.add(_propose_row("prop-1", 60))
    session.add(_execute_row("prop-1", 50))
    session.commit()
    _apply_handler_directly(session, 13, 70)
    assert _param_value(session) is None, "the pre-rung handler itself carries the poison"


# --- endpoint layer: the informational answer is the truth --------------------


@pytest.fixture
def wired_rpc(monkeypatch):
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
async def test_p10_endpoint_executed_is_apply_truth_not_existence(wired_rpc, post_rung):
    """The verbatim chain-side surface: a sealed-but-declined EXECUTE leaves
    ``executed`` false — pre-fix the flag read bare existence and reported
    the refused execution as executed. Once a recovery execute applies, the
    flag flips and names the applied row."""
    module, engine = wired_rpc
    with Session(engine) as s:
        s.add(_propose_row("prop-1", 60))
        s.add(_execute_row("prop-1", 50))
        s.commit()
    declined = await _rpc_show(module, "prop-1")
    assert declined["executed"] is False, "a sealed-but-declined EXECUTE is not an execution"
    assert declined["execute_tx_hash"] is None
    with Session(engine) as s:
        s.add(_execute_row("prop-1", 70))
        s.commit()
    recovered = await _rpc_show(module, "prop-1")
    assert recovered["executed"] is True
    assert recovered["execute_tx_hash"] == "tx_exec_prop-1_70", "the hash names the execute that applied"
    assert recovered["execute_block_height"] == 70
