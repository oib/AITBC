"""#5293 — missing or unreadable header fields must refuse, not skip.

The audit: a missing/unreadable timestamp silently became datetime.now —
a different value on every importing node, and useless besides because the
block hash covers the original time text so no re-served copy ever verifies.
A missing aux root skipped its comparison entirely, and the account-root
requirement lived in a setting manual sync_cli resyncs never load.

The fix (v52 rung): import refuses all three shapes, and the PBFT vote
path refuses the same shapes shallowly — absence and unparseability need
no state. Harness: real ChainSync import with honestly-computed roots
(the test_account_isolation_v22 vocabulary), era fixture arming v8+ rungs;
v51/v52 armed per-test so pre-rung controls stay honest.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state import side_root_shadow
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

CHAIN = "hf-5293"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        # base era v8..v50; rungs 51+ are per-test territory. The cap is structural:
        # an exclusion list is what went stale when v54/v55 landed and silently
        # re-armed the rungs under test in the pre-rung controls (#5323).
        if 8 <= version <= 50:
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

    def arm52():
        monkeypatch.setattr(txmeta.settings, "state_transition_v52_height", 1, raising=False)

    return engine, factory, arm52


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


def _roots_after_apply(engine, txs: list[dict[str, Any]], height: int = 1) -> tuple[str, str]:
    """Apply the txs on clean state exactly as the importer would, read the
    resulting roots, roll back — the honest roots a correct block carries."""
    st = StateTransition()
    ver = get_block_version_for_height(height)
    with Session(engine) as session:
        for tx in txs:
            data = dict(tx)
            data.setdefault("value", data.get("amount", 0))
            st.apply_transaction_guarded(session, CHAIN, data, data["tx_hash"], block_version=ver, block_height=height)
        session.flush()
        root = compute_state_root_full(session, CHAIN)
        aux = side_root_shadow.committed_fingerprint(session.connection().connection, ver)["fingerprint"]
        session.rollback()
    return root, aux


def _block(txs: list[dict[str, Any]], height: int, state_root: str, aux: str, **overrides: Any) -> dict[str, Any]:
    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": len(txs),
        "state_root": state_root,
        "aux_state_root": aux,
        "block_metadata": json.dumps({"state_transition_version": get_block_version_for_height(height)}),
        "signature": "",
        "transactions": txs,
    }
    b.update(overrides)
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


def test_p1_unreadable_time_refused_post_rung(harness):
    """The audit's exact repro: the time text 'made up' must refuse post-v52 —
    not silently become a different datetime.now on every node."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "aa" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    block = _block([tx], 1, root, aux, timestamp="made up")
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is False, "unreadable header time must refuse post-v52"
    assert "timestamp" in (result.reason or ""), f"unexpected refusal reason: {result.reason}"


def test_p2_unreadable_time_legacy_accepted_pre_rung(harness):
    """Replay control: pre-v52 the fallback behavior stays byte-identical —
    the audit's live-chain state replays exactly as before."""
    engine, factory, _arm52 = harness  # v52 NOT armed
    tx = _transfer("0x" + "bb" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    block = _block([tx], 1, root, aux, timestamp="made up")
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is True, f"pre-rung legacy must replay unchanged: {result.reason}"


def test_p3_missing_state_root_refused_post_rung(harness):
    """No setting, no dependence on what sync_cli loads: missing account root
    is a consensus-rule refusal at v52."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "cc" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    # the proposer signs the header WITH the missing field — the hash is
    # computed over the empty root, exactly the audit's attack shape
    block = _block([tx], 1, "", aux)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is False, "missing state root must refuse post-v52"
    assert "state root" in (result.reason or "").lower(), f"unexpected reason: {result.reason}"


def test_p4_missing_aux_root_refused_post_rung(harness):
    """The side-table root comparison must not skip on absence."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "dd" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    block = _block([tx], 1, root, "")
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is False, "missing aux root must refuse post-v52"
    assert "aux" in (result.reason or "").lower(), f"unexpected reason: {result.reason}"


def test_p5_honest_block_imports_post_rung(harness):
    """The positive control: a complete correct block imports at v52 — the
    refusals must not brick honest traffic. Carries correct computed roots,
    parseable time, and every field."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "ee" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    block = _block([tx], 1, root, aux)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True, f"honest block must import at v52: {result.reason}"


def test_p6_voter_shallow_check_refuses_the_three_shapes(harness):
    """The vote path: absence and unparseability need no state — the shallow
    check refuses the audit's three cases and passes an honest header."""
    from aitbc_chain.consensus.pbft_vc_engine import _header_shallow_readable

    base = {"timestamp": T0.isoformat(), "state_root": "0x" + "11" * 32, "aux_state_root": "0x" + "22" * 32}
    assert _header_shallow_readable(base) is None
    assert _header_shallow_readable({**base, "timestamp": "made up"}) == "header timestamp unreadable"
    assert _header_shallow_readable({**base, "timestamp": None}) == "header timestamp missing"
    assert _header_shallow_readable({**base, "state_root": ""}) == "state root missing"
    assert _header_shallow_readable({**base, "aux_state_root": None}) == "aux state root missing"


def test_p7_missing_roots_refuse_under_bulk_skip(harness):
    """The bulk-sync / sync_cli shape: comparison is skipped for catch-up,
    but absence is a malformed header, not a comparison outcome — both
    missing roots must refuse even with skip_state_root_validation=True."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "ab" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    block = _block([tx], 1, "", aux)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is False, "missing state root must refuse even under bulk skip"
    block = _block([tx], 1, root, "")
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is False, "missing aux root must refuse even under bulk skip"


def test_p8_honest_block_imports_under_bulk_skip(harness):
    """Bulk catch-up control: a complete block still imports with comparison
    skipped — the absence refusals must not brick honest bulk sync."""
    engine, factory, arm52 = harness
    arm52()
    tx = _transfer("0x" + "cd" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    block = _block([tx], 1, root, aux)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is True, f"honest bulk import must succeed: {result.reason}"
