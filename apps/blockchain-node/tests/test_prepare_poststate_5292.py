"""#5292 — a wrong-result block must get no prepare vote from a correct node.

The audit's chain halt: PBFT voters checked author/signature/hash but never
the block's result, so a wrong-root block certified, correct nodes refused
it at import, and the certificate then blocked every rival at that height
forever — a total liveness loss although 3/4 of the fleet was healthy.

The fix: the post-state probe runs at the proposal-body gate, before any
prepare vote can flow. All correct nodes share consensus state, so the
verdict is uniform — the bad block never certifies, the view change
rotates, and the next validator completes the height.

These pins drive `_vc_post_state_refusal` directly through a minimal host —
the behavioral core. The probe runs against real chain state (the 5293
harness vocabulary): real importer rules on a real snapshot.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.consensus.pbft_vc_engine import _VcEngineMixin
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state import side_root_shadow
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height as _ver
from sqlmodel import Session, create_engine, select

CHAIN = "pf-5292"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)


class _ProbeHost(_VcEngineMixin):
    """Minimal host for the probe gate — wires the session factory exactly the
    way the production engine does after the #5292 wiring fix: constructor-
    carried on the engine itself (``_chain_state_session_factory``). The
    pre-fix shape read a ``_session_factory`` attribute off the consensus
    object that production never provides — the phantom interface the
    reproduction analysis caught."""

    def __init__(self, session_factory: Any, chain_id: str) -> None:
        self.consensus = _ConsensusStub()
        self._chain_state_session_factory = session_factory
        self._chain_id = chain_id


class _ConsensusStub:
    """The production consensus object carries NO session factory attribute
    the probe may read — the stub deliberately mirrors that absence."""


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        if version >= 8:
            monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
        session.add(
            Block(
                chain_id=CHAIN,
                height=0,
                hash="0x" + "00" * 32,
                parent_hash="0x00",
                proposer="genesis",
                timestamp=T0,
                tx_count=0,
            )
        )
        session.flush()
        genesis = session.exec(select(Block).where(Block.chain_id == CHAIN, Block.height == 0)).one()
        genesis.state_root = compute_state_root_full(session, CHAIN)
        session.commit()

    def arm_probe():
        monkeypatch.setattr(txmeta.settings, "attestation_post_state_height", 1, raising=False)

    return engine, factory, arm_probe


def _transfer(tx_hash: str, nonce: int = 0) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": ADDR_B,
        "amount": 5,
        "value": 5,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _correct_roots(engine, txs, height=1):
    st = StateTransition()
    with Session(engine) as session:
        for tx in txs:
            data = dict(tx)
            data.setdefault("value", data.get("amount", 0))
            st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=_ver(height), block_height=height
            )
        session.flush()
        root = compute_state_root_full(session, CHAIN)
        aux = side_root_shadow.committed_fingerprint(session.connection().connection, _ver(height))["fingerprint"]
        session.rollback()
    return root, aux


def _body(txs, height, state_root, aux) -> dict[str, Any]:
    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": len(txs),
        "state_root": state_root,
        "aux_state_root": aux,
        "block_metadata": json.dumps({"state_transition_version": _ver(height)}),
        # non-empty proposer signature — its cryptographic validity is the
        # store gauntlet's check (proposal_body_signed), not the probe's;
        # the probe contract only requires presence
        "signature": "0x" + "ab" * 65,
        "transactions": txs,
    }
    # the probe re-runs the real importer — the body must carry the hash the
    # importer expects, computed exactly as the block pipeline does
    b["hash"] = compute_block_hash(
        CHAIN,
        height,
        b["parent_hash"],
        str(b["timestamp"]),
        [t["tx_hash"] for t in txs],
        b["proposer"],
        b.get("state_root") or "",
        b.get("bridge_state_root") or "",
        b.get("aux_state_root") or "",
    )
    return b


def _refusal(factory, body) -> str | None:
    host = _ProbeHost(factory, CHAIN)
    return asyncio.run(host._vc_post_state_refusal(int(body["height"]), body))


def test_p1_wrong_root_body_refused(harness):
    """The audit's exact scenario: the body's claimed post-state does not
    reproduce under real importer rules — no prepare vote may flow."""
    engine, factory, arm_probe = harness
    arm_probe()
    tx = _transfer("0x" + "aa" * 32)
    root, aux = _correct_roots(engine, [tx])
    wrong_root = "0x" + "ff" * 32
    assert wrong_root != root
    body = _body([tx], 1, wrong_root, aux)
    refusal = _refusal(factory, body)
    assert refusal is not None, "wrong-root body must refuse — this is the chain-halt mechanism dying"
    assert "state" in refusal or "root" in refusal or "mismatch" in refusal, f"unexpected refusal shape: {refusal}"


def test_p2_correct_body_passes(harness):
    """A correct block passes the probe — valid traffic must never pay for
    the protection."""
    engine, factory, arm_probe = harness
    arm_probe()
    tx = _transfer("0x" + "bb" * 32)
    root, aux = _correct_roots(engine, [tx])
    body = _body([tx], 1, root, aux)
    _r = _refusal(factory, body)
    assert _r is None, f"correct body must pass the probe, got: {_r}"


def test_p3_gate_unset_no_probe(harness):
    """Dormant while the gate is unset — no snapshot cost, byte-identical
    legacy behavior."""
    engine, factory, _arm = harness  # probe NOT armed
    tx = _transfer("0x" + "cc" * 32)
    root, aux = _correct_roots(engine, [tx])
    body = _body([tx], 1, "0x" + "ff" * 32, aux)  # wrong root — irrelevant, gate dormant
    assert _refusal(factory, body) is None, "unarmed gate must never probe"


def test_p4_no_state_access_fails_closed(harness):
    """A node that cannot reach its chain state must not vote on what it
    cannot verify — fail closed, never a free pass."""
    engine, factory, arm_probe = harness
    arm_probe()
    tx = _transfer("0x" + "dd" * 32)
    root, aux = _correct_roots(engine, [tx])
    body = _body([tx], 1, root, aux)
    host = _ProbeHost(None, CHAIN)
    refusal = asyncio.run(host._vc_post_state_refusal(1, body))
    assert refusal == "no_state_access"
