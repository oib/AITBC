"""#1314 V-site empirical legs — the MC2 follow-up for the sites
``test_v24_mutants_mc.py`` could only cover statically.

That file's per-V-site table left V1 (escrow custody reads), V2 (governance
executor funding) and V5 (proposer pre-check) as "statically exposed — needs
full fixture". This module builds those fixtures and measures the same
exposed-vs-masked question empirically: each leg pins a stale ORM ``Account``
in the session identity map, diverges the row with raw SQL, then runs the
decision-path read twice — once under ``pre1314_world`` (both #1314 layers
removed: ParitySession expire-on-write no-op'd AND every
``read_current_account`` call site shimmed to the pre-#1314
``session.get`` + attribute read) and once on the live tree.

Per-site results (verified by the legs below):

| V-site | read | pre-#1314 world | live v24 |
|---|---|---|---|
| V1 release/refund custody (state_transition.py ~:2205 validate, ~:2733 apply) | ``_escrow_address(job_id)`` account | EXPOSED — stale 7000 passes where authoritative 4000 refuses; the apply re-check is reached only under the mutant and the custody row is overdrawn to -2000 | masked — validate refuses ``insufficient balance: 4000 < 6000`` |
| V1 fee-sweep custody (~:2250 validate, ~:2780 apply) | same helper, ESCROW_FEE_SWEEP branch | EXPOSED — same shape, sweep applies and drives custody negative | masked — same refusal |
| V2 executor funding (:671, ``_validate_authority_parameter_value``) | ``governance_executors`` candidate accounts | EXPOSED — stale funded balance passes the A5 floor where the authoritative 0-balance read refuses; full ``validate_transaction`` leg confirms the wiring | masked — ``GOVERNANCE_EXECUTE rejected: ... no member holding the executor minimum`` |
| V5 proposer pre-check (``poa_tx_pipeline._seq_sender_scalars`` via ``_process_txs_sequential``) | sender via ``account_map``/``read_current_account`` | EXPOSED both directions — stale-high seals an overdraw end-to-end (pre-check AND the apply-side V4 read are both shimmed), stale-low wrongly excludes a valid tx | masked — authoritative read decides at the pre-check |

V1 apply-site note: the apply-phase custody re-checks (:2733/:2780) share the
identical ``read_current_account`` helper as the validate-phase checks and no
write touches the custody account between the two reads inside one apply, so
the apply read cannot diverge on its own — it is covered empirically as the
second stale read the mutant's successful overdraw proves was also served
from the identity map.

Mutant machinery reuses ``_orm_account_shim`` from
``test_v24_mutants_mc``; the local ``pre1314_world`` inlines the same
expire-on-write no-op (ruff strips fixture-function imports as unused, so
the ``layer1_expire_disabled`` fixture cannot be depended on across
modules) and additionally shims ``read_current_account`` in
``consensus.poa_tx_pipeline`` — the V5 site lives in the proposer pipeline
module (split out of ``consensus.poa`` after the legs were written), which the MC
file's fixture never patched.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlmodel import Session

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, ChainParameter
from aitbc_chain.base_models import Transaction as ChainTransaction
from aitbc_chain.config import settings
from aitbc_chain.consensus import poa_tx_pipeline as poa_pipeline_mod
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.database import ParitySession, prod_parity_sessionmaker
from aitbc_chain.state import state_transition as st_mod
from aitbc_chain.state.state_transition import StateTransition

from .test_apply_parity import (
    AUTH,
    AUTH_KEY,
    CHAIN,
    ESCROW_ADDR,
    ESCROW_JOB,
    HEIGHT,
    LOCK_HEIGHT,
    PROVIDER,
    _attach_sender_sig,
    _hash,
    _new_engine,
    _seed_common,
    _seed_escrow_lock,
    _tx,
)
from .test_tx_nonce_per_block_invariants import (
    ADDR_S,
    BALANCE0,
    NONCE0,
    _make_db,
    _signed_tx,
)
from .test_tx_nonce_per_block_invariants import (
    CHAIN as NCHAIN,
)
from .test_v24_mutants_mc import MC_TS, V24, _orm_account_shim

# ---------------------------------------------------------------------------
# shared mutant + helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def pre1314_world(monkeypatch):
    """MC2 mutant extended to the proposer: both #1314 layers removed.

    Layer 1 (ParitySession expire-on-write) is no-op'd exactly as the MC
    file's ``layer1_expire_disabled`` does — inlined here because ruff strips
    fixture-function imports as unused. Layer 2 is shimmed at every
    ``read_current_account`` call site the legs can reach —
    ``state_transition`` (V1/V2) and ``consensus.poa_tx_pipeline`` (V5). The remaining
    importers (admission/liquidity/sync) are patched too so the world is
    faithful wherever a leg's apply path might drift."""
    monkeypatch.setattr(ParitySession, "_expire_written_tables", lambda self, tables: None)
    monkeypatch.setattr(st_mod, "read_current_account", _orm_account_shim)
    monkeypatch.setattr(poa_pipeline_mod, "read_current_account", _orm_account_shim)
    from aitbc_chain import sync_block_import
    from aitbc_chain.state import admission_authority, liquidity_transition

    for mod in (admission_authority, liquidity_transition, sync_block_import):
        if hasattr(mod, "read_current_account"):
            monkeypatch.setattr(mod, "read_current_account", _orm_account_shim)


def _apply24(st: StateTransition, session: Session, tx: dict[str, Any]) -> tuple[bool, str]:
    """``apply_transaction_guarded`` at block_version=24 — same call shape as
    the MC file's ``_mc5_apply``."""
    data = dict(tx)
    data.setdefault("value", data.get("amount", 0))
    return st.apply_transaction_guarded(
        session, CHAIN, data, tx["tx_hash"], block_version=V24, block_height=HEIGHT, block_time=MC_TS
    )


def _escrow_sweep_tx(label: str, job_id: str, value: int) -> dict[str, Any]:
    """Authority-signed ESCROW_FEE_SWEEP on the parity chain."""
    tx = _tx(
        AUTH,
        FEE_RECIPIENT,
        value,
        "ESCROW_FEE_SWEEP",
        {"job_id": job_id, "action": "escrow_fee_sweep"},
    )
    _attach_sender_sig(tx, AUTH_KEY)
    tx["tx_hash"] = _hash("vsite-sweep", label)
    return tx


def _release_tx(label: str, value: int) -> dict[str, Any]:
    """Authority-signed ESCROW_RELEASE paying the seeded lock's provider."""
    tx = _tx(AUTH, PROVIDER, value, "ESCROW_RELEASE", {"job_id": ESCROW_JOB})
    _attach_sender_sig(tx, AUTH_KEY)
    tx["tx_hash"] = _hash("vsite-release", label)
    return tx


def _account_scalars(session: Session, address: str, chain_id: str = CHAIN) -> tuple[int, int]:
    """Raw ``(balance, nonce)`` — DB truth inside the open transaction,
    bypassing the ORM identity map (same convention as the MC/nonce files)."""
    row = session.execute(
        text("SELECT balance, nonce FROM account WHERE chain_id = :c AND address = :a"),
        {"c": chain_id, "a": address},
    ).one()
    return int(row[0]), int(row[1])


def _pin_then_raw_update(session: Session, address: str, *, balance: int) -> Account:
    """Pin ``address``'s Account in the identity map, then raw-SQL its balance
    — the stale-identity-map fixture every leg below discriminates on. The
    returned object MUST stay referenced: the identity map holds it weakly."""
    obj = session.get(Account, (CHAIN, address))
    assert obj is not None
    before = obj.balance
    session.execute(
        text("UPDATE account SET balance = :b WHERE chain_id = :c AND address = :a"),
        {"b": balance, "c": CHAIN, "a": address},
    )
    assert obj.balance == before  # ORM still serves the pre-write value
    return obj


# ---------------------------------------------------------------------------
# V1 — escrow custody reads (state_transition.py ~:2205/:2250 validate,
# ~:2733/:2780 apply). Two tx types share the branch shape; one leg each.
# ---------------------------------------------------------------------------

SWEEP_JOB = "job-v1-sweep"
SWEEP_ESCROW = st_mod._escrow_address(SWEEP_JOB)
FEE_RECIPIENT = canonical_address("0x" + "fe" * 20)

RELEASE_VALUE = 6_000
CUSTODY_PINNED = 7_000  # _seed_escrow_lock funds the custody account with this
CUSTODY_DB = 4_000  # raw-SQL drop: below RELEASE_VALUE, above nothing


def _v1_release_engine(tmp_path, tag: str):
    engine = _new_engine(tmp_path, tag)
    with Session(engine) as s:
        _seed_common(s)
        _seed_escrow_lock(s)  # custody 7000 + confirmed v9 ESCROW_LOCK (value 7000)
        s.commit()
    return engine


def test_v1_release_custody_exposed_without_layer2(tmp_path, pre1314_world):
    """V1 release/refund custody, mutant: EXPOSED. The pinned escrow object
    serves stale 7000 to BOTH the validate read (~:2205) and the apply
    re-check (~:2733 — reached only because the mutant's validate passed),
    so the release applies and the raw ``balance - value`` drives the real
    4000 row to -2000. #1307's sender refresh never touches the per-job
    escrow account — nothing masks this site."""
    engine = _v1_release_engine(tmp_path, "v1-rel-mut")
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, ESCROW_ADDR, balance=CUSTODY_DB)
        assert pinned.balance == CUSTODY_PINNED

        ok, err = _apply24(st, session, _release_tx("mut", RELEASE_VALUE))
        assert ok, f"expected stale-pass divergence, got refusal: {err}"
        # Custody overdrawn: 4000 - 6000. The apply-phase read served the
        # same stale 7000 the validate-phase read did.
        assert _account_scalars(session, ESCROW_ADDR) == (-2_000, 0)
        session.rollback()


def test_v1_release_custody_control_refuses_at_v24(tmp_path):
    """Control (no mutant): the identical fixture refuses at validate —
    ``read_current_account`` sees the raw-written 4000 and the release
    never reaches apply."""
    engine = _v1_release_engine(tmp_path, "v1-rel-ctl")
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, ESCROW_ADDR, balance=CUSTODY_DB)
        assert pinned.balance == CUSTODY_PINNED

        ok, err = _apply24(st, session, _release_tx("ctl", RELEASE_VALUE))
        assert not ok, f"expected authoritative refusal, got apply: {err}"
        assert "insufficient balance" in err and "4000" in err
        assert _account_scalars(session, ESCROW_ADDR) == (CUSTODY_DB, 0)
        session.rollback()


def _v1_sweep_engine(tmp_path, tag: str):
    engine = _new_engine(tmp_path, tag)
    with Session(engine) as s:
        _seed_common(s)
        s.add(
            ChainParameter(
                chain_id=CHAIN,
                parameter="escrow_fee_recipient",
                value=FEE_RECIPIENT,
                applied_height=None,
            )
        )
        s.add(Account(chain_id=CHAIN, address=SWEEP_ESCROW, balance=9_000, nonce=0))
        s.commit()
    return engine


def test_v1_sweep_custody_exposed_without_layer2(tmp_path, pre1314_world):
    """V1 fee-sweep custody, mutant: EXPOSED — the ~:2250/~:2780 pair. A job
    with no lock rows has ``remaining=0`` so the v23 sweep ceiling is the
    whole custody balance; the only thing standing between the sweep and an
    overdraw is the custody read, which the shim serves stale (9000 vs the
    real 4000)."""
    engine = _v1_sweep_engine(tmp_path, "v1-swp-mut")
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, SWEEP_ESCROW, balance=CUSTODY_DB)
        assert pinned.balance == 9_000

        ok, err = _apply24(st, session, _escrow_sweep_tx("mut", SWEEP_JOB, RELEASE_VALUE))
        assert ok, f"expected stale-pass divergence, got refusal: {err}"
        assert _account_scalars(session, SWEEP_ESCROW) == (-2_000, 0)
        # Sender pays only the fee; the fee recipient got the swept value.
        assert _account_scalars(session, FEE_RECIPIENT) == (RELEASE_VALUE, 0)
        session.rollback()


def test_v1_sweep_custody_control_refuses_at_v24(tmp_path):
    """Control (no mutant): same fixture, authoritative read refuses."""
    engine = _v1_sweep_engine(tmp_path, "v1-swp-ctl")
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, SWEEP_ESCROW, balance=CUSTODY_DB)
        assert pinned.balance == 9_000

        ok, err = _apply24(st, session, _escrow_sweep_tx("ctl", SWEEP_JOB, RELEASE_VALUE))
        assert not ok, f"expected authoritative refusal, got apply: {err}"
        assert "insufficient balance" in err and "4000" in err
        assert _account_scalars(session, SWEEP_ESCROW) == (CUSTODY_DB, 0)
        session.rollback()


# ---------------------------------------------------------------------------
# V2 — governance executor funding (state_transition.py :671 inside
# ``_validate_authority_parameter_value``). Two legs: the helper directly,
# then the full ``validate_transaction`` GOVERNANCE_EXECUTE path.
# ---------------------------------------------------------------------------

EXEC_KEY = "0x" + "ef" * 32
EXEC = derive_ethereum_address(EXEC_KEY)
EXEC_FEE = DEFAULT_TX_FEE_UNITS  # == _EXECUTOR_MIN_BALANCE_UNITS
PROPOSAL_ID = "prop-v2-1"
EXEC_PAYLOAD = {
    "action": "parameter_change",
    "parameter": "governance_executors",
    "value": EXEC,
}


def _v2_engine(tmp_path, tag: str, *, with_execute_fixture: bool):
    engine = _new_engine(tmp_path, tag)
    with Session(engine) as s:
        if with_execute_fixture:
            _seed_common(s)  # AUTH account + governance_executors=AUTH + lock block
            s.add(
                ChainTransaction(
                    chain_id=CHAIN,
                    tx_hash=_hash("gov-propose", PROPOSAL_ID),
                    block_height=LOCK_HEIGHT,
                    sender=AUTH,
                    recipient=AUTH,
                    payload={"proposal_id": PROPOSAL_ID, "execution_payload": dict(EXEC_PAYLOAD)},
                    type="GOVERNANCE_PROPOSE",
                    value=0,
                    fee=0,
                    nonce=0,
                    status="confirmed",
                )
            )
        s.add(Account(chain_id=CHAIN, address=EXEC, balance=EXEC_FEE, nonce=0))
        s.commit()
    return engine


def _v2_execute_tx(label: str) -> dict[str, Any]:
    tx = _tx(
        AUTH,
        AUTH,
        0,
        "GOVERNANCE_EXECUTE",
        {"proposal_id": PROPOSAL_ID, "executor": AUTH, "execution_payload": dict(EXEC_PAYLOAD)},
    )
    _attach_sender_sig(tx, AUTH_KEY)
    tx["tx_hash"] = _hash("vsite-exec", label)
    return tx


def test_v2_executor_funding_helper_exposed_without_layer2(tmp_path, pre1314_world):
    """V2 helper leg, mutant: EXPOSED. The candidate executor's ORM object is
    pinned at exactly the A5 floor (``DEFAULT_TX_FEE_UNITS``) while the row
    was raw-dropped to floor-1 — the shimmed read still sees 'funded' and
    the value check returns None where the authoritative read refuses."""
    engine = _v2_engine(tmp_path, "v2-helper-mut", with_execute_fixture=False)
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, EXEC, balance=EXEC_FEE - 1)
        assert pinned.balance == EXEC_FEE

        err = st_mod._validate_authority_parameter_value(session, CHAIN, "governance_executors", EXEC, 0, block_version=V24)
        assert err is None, f"expected stale-pass divergence, got refusal: {err}"
        session.rollback()


def test_v2_executor_funding_helper_control_refuses(tmp_path):
    """Control (no mutant): the same pinned-then-dropped candidate refuses —
    no executor list member holds the minimum."""
    engine = _v2_engine(tmp_path, "v2-helper-ctl", with_execute_fixture=False)
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, EXEC, balance=EXEC_FEE - 1)
        assert pinned.balance == EXEC_FEE

        err = st_mod._validate_authority_parameter_value(session, CHAIN, "governance_executors", EXEC, 0, block_version=V24)
        assert err is not None and "no member holding the executor minimum" in err
        session.rollback()


def test_v2_execute_validate_exposed_without_layer2(tmp_path, pre1314_world):
    """V2 full-path leg, mutant: EXPOSED. A sealed GOVERNANCE_PROPOSE binds
    the execute's payload, AUTH is a configured executor, and the only
    failing check is the candidate-funding read — which the shim serves
    stale, so ``validate_transaction`` returns valid where the live tree
    refuses. Isolates that the V2 site is reachable through the real
    decision path, not just the helper."""
    engine = _v2_engine(tmp_path, "v2-val-mut", with_execute_fixture=True)
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, EXEC, balance=EXEC_FEE - 1)
        assert pinned.balance == EXEC_FEE

        ok, msg = st.validate_transaction(
            session,
            CHAIN,
            _v2_execute_tx("mut"),
            _hash("vsite-exec", "mut"),
            block_version=V24,
            block_height=HEIGHT,
        )
        assert ok, f"expected stale-pass divergence, got refusal: {msg}"
        session.rollback()


def test_v2_execute_validate_control_refuses(tmp_path):
    """Control (no mutant): identical fixture — the authoritative read sees
    floor-1 and the execute is refused at the v12 value check, before the
    v13 binding is even scored."""
    engine = _v2_engine(tmp_path, "v2-val-ctl", with_execute_fixture=True)
    st = StateTransition()
    with prod_parity_sessionmaker(bind=engine)() as session:
        pinned = _pin_then_raw_update(session, EXEC, balance=EXEC_FEE - 1)
        assert pinned.balance == EXEC_FEE

        tx = _v2_execute_tx("ctl")
        ok, msg = st.validate_transaction(session, CHAIN, tx, tx["tx_hash"], block_version=V24, block_height=HEIGHT)
        assert not ok, f"expected authoritative refusal, got valid: {msg}"
        assert "no member holding the executor minimum" in msg
        session.rollback()


# ---------------------------------------------------------------------------
# V5 — proposer pre-check (``poa_tx_pipeline`` inside ``_process_txs_sequential``).
# The ``account_map`` object is the pinned stale instance; the read at >=24
# must bypass it. Both divergence directions are pinned.
# ---------------------------------------------------------------------------


def _v5_proposer() -> PoAProposer:
    """Minimal proposer — same ``__new__`` trick as
    ``tests/consensus/test_drain_skip_rejected.py``: ``_process_txs_sequential``
    only needs ``_config.chain_id`` and ``_logger``."""
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(chain_id=NCHAIN)
    proposer._logger = MagicMock()
    return proposer


def _v5_pending_tx(tx: dict[str, Any]):
    return SimpleNamespace(tx_hash=tx["tx_hash"], content=tx)


def _v5_run(session: Session, ptx: Any, account_map: dict[str, Account]):
    """One-tx sequential proposal pass at block_version=24 (the height
    ladder is armed via ``settings.state_transition_v24_height``)."""
    rejected: list[tuple[Any, str]] = []
    processed, _changed, ok = _v5_proposer()._process_txs_sequential(
        session,
        [ptx],
        account_map,
        {},
        next_height=100,
        timestamp=MC_TS,
        rejected=rejected,
    )
    return processed, rejected, ok


def _v5_pin_sender(session: Session, *, db_balance: int) -> dict[str, Account]:
    """Pin ADDR_S's Account (ORM BALANCE0) and raw-SQL the row to
    ``db_balance``; return the production-shaped ``account_map``
    (``{acc.address: acc}`` like ``_collect_proposal_txs``)."""
    acct = session.get(Account, (NCHAIN, ADDR_S))
    assert acct is not None and acct.balance == BALANCE0 and acct.nonce == NONCE0
    session.execute(
        text("UPDATE account SET balance = :b WHERE chain_id = :c AND address = :a"),
        {"b": db_balance, "c": NCHAIN, "a": ADDR_S},
    )
    assert acct.balance == BALANCE0  # identity map still stale
    return {acct.address: acct}


@pytest.fixture()
def v24_height_armed(monkeypatch):
    """Arm the v24 height so ``get_block_version_for_height(100) == 24`` —
    the proposer's pre-check gate is height-derived, not a contextvar."""
    monkeypatch.setattr(settings, "state_transition_v24_height", 1)


def test_v5_stale_high_seals_overdraw_without_layer2(tmp_path, pre1314_world, v24_height_armed):
    """V5 stale-high, mutant: EXPOSED. ORM serves BALANCE0 (1e9) while the
    row was raw-dropped to 500M; the tx costs ~900M+fee — under the floor
    for the real row but under the stale ORM value. In the pre-#1314 world
    the tx seals end-to-end: the shimmed pre-check admits it AND the
    apply-side V4 sender read (the same ``read_current_account`` helper,
    also shimmed) passes on the stale object, so the raw debit drives the
    sender to -400360000. The live tree refuses at the pre-check — see the
    control leg."""
    engine, _factory = _make_db(tmp_path / "v5-high-mut.db")
    tx = _signed_tx(NONCE0, 900_000_000, label="v5-high-mut")
    ptx = _v5_pending_tx(tx)
    with prod_parity_sessionmaker(bind=engine)() as session:
        account_map = _v5_pin_sender(session, db_balance=500_000_000)

        processed, rejected, ok = _v5_run(session, ptx, account_map)
        assert ok is True
        assert rejected == []
        assert processed == [ptx]
        # 500_000_000 - (900_000_000 + FEE): the sealed overdraw.
        balance, nonce = _account_scalars(session, ADDR_S, NCHAIN)
        assert balance == 500_000_000 - 900_000_000 - DEFAULT_TX_FEE_UNITS
        assert nonce == NONCE0 + 1
        session.rollback()


def test_v5_stale_high_control_rejects_at_precheck(tmp_path, v24_height_armed):
    """Control (no mutant): the same fixture is refused by the pre-check
    itself — ``read_current_account`` sees the real 500M and the tx never
    reaches apply."""
    engine, _factory = _make_db(tmp_path / "v5-high-ctl.db")
    tx = _signed_tx(NONCE0, 900_000_000, label="v5-high-ctl")
    ptx = _v5_pending_tx(tx)
    with prod_parity_sessionmaker(bind=engine)() as session:
        account_map = _v5_pin_sender(session, db_balance=500_000_000)

        processed, rejected, ok = _v5_run(session, ptx, account_map)
        assert ok is True
        assert processed == []
        assert len(rejected) == 1
        assert "insufficient balance (has 500000000" in rejected[0][1]
        session.rollback()


def test_v5_stale_low_excludes_valid_tx_without_layer2(tmp_path, pre1314_world, v24_height_armed):
    """V5 stale-low, mutant: EXPOSED (exclude side). ORM serves BALANCE0
    (1e9) while the row was raw-raised to 2e9; the tx costs ~1.5e9+fee —
    affordable on the real row, unaffordable on the stale ORM value. The
    pre-#1314 world drops a tx the live tree includes."""
    engine, _factory = _make_db(tmp_path / "v5-low-mut.db")
    tx = _signed_tx(NONCE0, 1_500_000_000, label="v5-low-mut")
    ptx = _v5_pending_tx(tx)
    with prod_parity_sessionmaker(bind=engine)() as session:
        account_map = _v5_pin_sender(session, db_balance=2_000_000_000)

        processed, rejected, ok = _v5_run(session, ptx, account_map)
        assert ok is True
        assert processed == []
        assert len(rejected) == 1
        assert "insufficient balance (has 1000000000" in rejected[0][1]
        session.rollback()


def test_v5_stale_low_control_includes_valid_tx(tmp_path, v24_height_armed):
    """Control (no mutant): the authoritative read sees the real 2e9, the
    pre-check passes, and apply seals the tx — ``processed`` carries it."""
    engine, _factory = _make_db(tmp_path / "v5-low-ctl.db")
    tx = _signed_tx(NONCE0, 1_500_000_000, label="v5-low-ctl")
    ptx = _v5_pending_tx(tx)
    with prod_parity_sessionmaker(bind=engine)() as session:
        account_map = _v5_pin_sender(session, db_balance=2_000_000_000)

        processed, rejected, ok = _v5_run(session, ptx, account_map)
        assert ok is True
        assert rejected == []
        assert len(processed) == 1 and processed[0].tx_hash == tx["tx_hash"]
        session.rollback()
