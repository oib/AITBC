"""AUDIT-BN-BLOCK-SAVEPOINT-DEPTH-1 (#5247) — a full pool must build a block,
up to the number the setting allows.

Pre-fix every transaction in the sequential pipeline left two savepoints open
(its own plus the guard's), and SQLAlchemy's commit cascade through the nested
chain cost call depth per level: at ~180 waiting transactions the recursion
limit killed the block-building turn — every proposer, every turn, until the
entries expired — while the setting allows 500.

The fix brackets each iteration region in one wrapper savepoint and releases
the per-tx savepoints immediately on success: no per-tx savepoint is ever
outermost-open (the lazy-BEGIN commit hazard fires only there), so releases
merge with pure SQL semantics — rollback coverage unchanged — and the chain
stays flat regardless of pool size.

Harness discipline (done-when 3): the deep pins drive the REAL builder —
``_propose_block`` with the real mempool drain, real collection, real pipeline,
real commit — at the node's normal call depth, with only consensus networking
faked (gates verdict, signing, broadcast). ``eth_account``'s import raises the
recursion limit to 100000, masking the production condition, so every pin
resets it to 1000.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc_chain.base_models import Account, Block, _to_ait_address
from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PROVEN_BUILDER_TX_CAPACITY, PoAProposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from sqlmodel import Session, create_engine, select

CHAIN = "savepoint-depth-5247"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
RECIPIENT_KEY = "0x" + "33" * 32
RECIPIENT = derive_ethereum_address(RECIPIENT_KEY)

PRODUCTION_RECURSION_LIMIT = 1000
SETTING_MAX = 500  # max_txs_per_block's configured ceiling — done-when 1 is at this number


@pytest.fixture()
def production_call_depth():
    """The node's own limit — importing eth_account raises it to 100000, so
    tests must set it back (the audit's explicit harness discipline)."""
    previous = sys.getrecursionlimit()
    sys.setrecursionlimit(PRODUCTION_RECURSION_LIMIT)
    try:
        yield
    finally:
        sys.setrecursionlimit(previous)


@pytest.fixture(params=[33, 39])
def rule_era(request, monkeypatch):
    """The live rule eras — v22+ arms the guard's per-tx savepoint (the second
    of the two per transaction). Test blocks build at height 1, so setting the
    rung threshold to 1 selects the era, exactly like the #5164 harness."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    monkeypatch.setattr(txmeta.settings, f"state_transition_v{request.param}_height", 1)
    return request.param


def _run_tag() -> str:
    """Per-test-unique hash prefix: ``StateTransition``'s processed-hash registry
    lives in-process, and deterministic tx hashes would collide across pins in
    one pytest session — the v33 pin's entries would replay-block the v39 pin's."""
    import uuid

    return uuid.uuid4().hex[:8]


def _keys_senders(n: int) -> tuple[list[str], list[str]]:
    keys = [f"0x{i + 1:064x}" for i in range(n)]
    return keys, [derive_ethereum_address(k) for k in keys]


def _transfer(tx_hash: str, key: str, sender: str, nonce: int = 0) -> dict[str, Any]:
    body: dict[str, Any] = {
        "from": sender,
        "to": RECIPIENT,
        "amount": 5,
        "fee": 1,
        "nonce": nonce,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    body["signature"] = sign_transaction_data(dict(body), key)
    return body


def _pending(content: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(tx_hash=content["tx_hash"], content=content, received_at=0.0, fee=1, size_bytes=200)


class _Pool:
    """Mempool double: the full pool drains exactly like the real
    non-reservation drain. Only the methods the real collection touches."""

    def __init__(self, txs: list[SimpleNamespace]):
        self._txs = list(txs)

    def pending_tx_hashes(self, chain_id: str) -> set[str]:
        return {tx.tx_hash for tx in self._txs}

    def drain(self, max_count: int, max_bytes: int, chain_id: str | None = None, mempool_hashes_out: Any = None):
        picked = self._txs[:max_count]
        if mempool_hashes_out is not None:
            mempool_hashes_out.update(tx.tx_hash for tx in picked)
        return picked

    def batch_remove(self, hashes, chain_id=None):
        return len(hashes)


def _make_engine(tmp_path, name: str = "chain.db"):
    engine = create_engine(f"sqlite:///{tmp_path / name}", echo=False)
    chain_metadata.create_all(engine)
    return engine


def _fund(engine, senders: list[str], balance: int = 10**9) -> None:
    with Session(engine) as session:
        for s in senders:
            session.add(Account(chain_id=CHAIN, address=_to_ait_address(s), balance=balance, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
        session.commit()


def _wire_full_builder(proposer: PoAProposer, mempool: _Pool, monkeypatch) -> None:
    """Everything between the mempool drain and the committed block is the real
    production machinery — collection, the sequential pipeline with its
    savepoints, assembly, and ``_commit_and_record_block``'s session.commit.
    Faked: consensus networking only (early gates hand over the pool, the round
    context is a fixed head, the gates pass, signing is trivial, broadcast
    succeeds)."""
    head = SimpleNamespace()
    head.timestamp = T0

    async def _early(*_a, **_k):
        return mempool

    async def _gates(*_a, **_k):
        return "ok"

    async def _broadcast(*_a, **_k):
        return True

    monkeypatch.setattr(proposer, "_passes_early_gates", _early)
    monkeypatch.setattr(proposer, "_resolve_proposal_head", lambda *_: (head, 1, b"parent", 1))
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "00" * 20, 0))
    monkeypatch.setattr(proposer, "_run_gates_released", _gates)
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: "sig")
    monkeypatch.setattr(proposer, "_broadcast_block", _broadcast)


def _full_builder(tmp_path, monkeypatch, n: int) -> tuple[PoAProposer, Any]:
    engine = _make_engine(tmp_path)
    keys, senders = _keys_senders(n)
    _fund(engine, senders)
    tag = _run_tag()
    contents = [_transfer(f"0x{tag}{i:056x}", keys[i], senders[i]) for i in range(n)]
    mempool = _Pool([_pending(c) for c in contents])
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=10_000_000,
        max_txs_per_block=SETTING_MAX,
    )
    proposer = PoAProposer(config=config, session_factory=lambda: Session(engine))
    proposer._logger = MagicMock()
    _wire_full_builder(proposer, mempool, monkeypatch)
    return proposer, engine


@pytest.mark.asyncio
async def test_p1_full_pool_builds_a_block_at_production_call_depth(tmp_path, monkeypatch, production_call_depth, rule_era):
    """done-when 1+3: the real builder, a pool at the setting's own ceiling
    (500 — far past the fatal ~180), the node's recursion limit, the live rule
    era — the turn completes and seals a block carrying the pool. Pre-fix this
    is the audit's failure verbatim: RecursionError inside the commit cascade,
    before a single block existed."""
    proposer, engine = _full_builder(tmp_path, monkeypatch, SETTING_MAX)
    sealed = await proposer._propose_block()
    assert sealed is True, "the builder turn must complete — pre-fix it died in the commit cascade"
    with Session(engine) as session:
        blocks = session.exec(select(Block).where(Block.chain_id == CHAIN)).all()
    assert len(blocks) == 1
    assert blocks[0].height == 1
    tx_count = len(blocks[0].transactions or [])
    assert tx_count == SETTING_MAX, f"the full pool must make the block up to the setting: {tx_count}/{SETTING_MAX}"


def _chain_depth(session: Session) -> int:
    """The session's open transaction-frame count — the savepoint nesting depth."""
    node = getattr(session, "_transaction", None)
    depth = 0
    while node is not None:
        depth += 1
        node = getattr(node, "_parent", None)
    return depth


def _drive_pipeline(engine, contents: list[dict[str, Any]], n_senders: int):
    """Drive the real sequential pipeline over ``contents`` inside one session —
    the same machinery the proposer runs — leaving the session open for the
    pin to inspect or terminate. Returns (session, processed, ok, rejected)."""
    session = Session(engine)
    session.begin()
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(chain_id=CHAIN)
    proposer._logger = MagicMock()
    pending = [_pending(c) for c in contents]
    accounts: dict[str, Account] = {}
    with Session(engine) as load:
        for row in load.exec(select(Account).where(Account.chain_id == CHAIN)).all():
            accounts[row.address] = row
    rejected: list[tuple[Any, str]] = []
    processed, changed, ok = proposer._process_txs_sequential(
        session,
        pending,
        accounts,
        {},
        next_height=1,
        timestamp=T0,
        rejected=rejected,
    )
    return session, processed, ok, rejected


def rule_era_height_version(height: int) -> int:
    from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height

    return get_block_version_for_height(height)


def test_p2_savepoint_chain_depth_stays_flat(tmp_path, monkeypatch, production_call_depth, rule_era):
    """The mechanism pin: with 120 transactions the open-savepoint chain stays
    at constant depth (wrapper + at most one open per-tx frame). Pre-fix the
    chain grew two levels per transaction — 241 deep here, ~1000 at the
    setting's ceiling — which is what the commit cascade recursed through."""
    engine = _make_engine(tmp_path)
    keys, senders = _keys_senders(120)
    _fund(engine, senders)
    tag = _run_tag()
    contents = [_transfer(f"0x{tag}{i:056x}", keys[i], senders[i]) for i in range(120)]
    session, processed, ok, _rejected = _drive_pipeline(engine, contents, 120)
    try:
        assert ok is True
        assert len(processed) == 120
        depth = _chain_depth(session)
        assert depth <= 4, f"savepoint chain depth {depth} grows with the pool — pre-fix it was 2 per transaction"
    finally:
        session.rollback()
        session.close()


def test_p3_outer_rollback_still_covers_everything(tmp_path, monkeypatch, production_call_depth, rule_era):
    """The atomicity invariant the left-open savepoints existed for: aborting
    the block (session rollback) after successful applies must persist NOTHING
    — not one account mutation. Immediate per-tx release merges each
    savepoint's writes into the wrapper, and the wrapper rolls back with the
    outer transaction — coverage is exactly what it was."""
    engine = _make_engine(tmp_path)
    keys, senders = _keys_senders(30)
    _fund(engine, senders, balance=10**9)
    tag = _run_tag()
    contents = [_transfer(f"0x{tag}{i:056x}", keys[i], senders[i]) for i in range(30)]
    session, processed, ok, _rejected = _drive_pipeline(engine, contents, 30)
    assert ok is True and len(processed) == 30
    session.flush()
    session.rollback()
    with Session(engine) as check:
        recipient_row = check.get(Account, (CHAIN, _to_ait_address(RECIPIENT)))
    assert recipient_row is not None
    assert recipient_row.balance == 0, "the abort must cover every merged write — nothing may survive the rollback"
    session.close()


def test_p4_poison_isolated_honest_transactions_seal(tmp_path, monkeypatch, production_call_depth, rule_era):
    """The #5164 containment under immediate release: one poisoned transaction
    among honest ones costs only itself — the honest ones process, the poison
    takes the terminal rejection trail. Immediate release must not weaken
    per-tx failure isolation: the poison's own savepoint still rolls back."""
    engine = _make_engine(tmp_path)
    keys, senders = _keys_senders(30)
    _fund(engine, senders, balance=10**9)
    tag = _run_tag()
    contents = [_transfer(f"0x{tag}{i:056x}", keys[i], senders[i]) for i in range(30)]
    poison_key = "0x" + "42" * 32
    poison_sender = derive_ethereum_address(poison_key)
    with Session(engine) as session:
        # funded with far less than it sends — the apply fails terminally
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(poison_sender), balance=1, nonce=0))
        session.commit()
    poison = _transfer(f"0x{tag}" + "ee" * 28, poison_key, poison_sender)
    poison["amount"] = 10**9
    poison["signature"] = sign_transaction_data({k: v for k, v in poison.items() if k != "signature"}, poison_key)
    contents.insert(15, poison)
    session, processed, ok, rejected = _drive_pipeline(engine, contents, 30)
    try:
        processed_hashes = {getattr(tx, "tx_hash", None) for tx in processed}
        assert f"0x{tag}" + "ee" * 28 not in processed_hashes, "the poison must not process"
        assert len(processed) == 30, f"honest transactions must survive the poison: {len(processed)}/30"
    finally:
        session.rollback()
        session.close()


@pytest.mark.asyncio
async def test_p5_follower_import_takes_the_large_block_at_production_call_depth(
    tmp_path, monkeypatch, production_call_depth, rule_era
):
    """The audit's untested half: an importing node must take the large block
    too. The follower's sequential import accumulated one open savepoint per
    transaction pre-fix — the same cascade at commit. Drive the real
    ``ChainSync.import_block`` at production depth with a 250-transaction
    block: it imports and commits."""
    from aitbc_chain.consensus.block_hash import compute_block_hash
    from aitbc_chain.database import prod_parity_sessionmaker
    from aitbc_chain.sync import ChainSync

    engine = _make_engine(tmp_path)
    factory = prod_parity_sessionmaker(engine)
    n = 250
    keys, senders = _keys_senders(n)
    height = 1
    with Session(engine) as session:
        for s in senders:
            session.add(Account(chain_id=CHAIN, address=s, balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=RECIPIENT, balance=0, nonce=0))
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
        session.commit()
    tag = _run_tag()
    txs = []
    for i in range(n):
        body = _transfer(f"0x{tag}{i:056x}", keys[i], senders[i])
        body["value"] = body["amount"]
        txs.append(body)
    ts = (T0 + timedelta(seconds=60)).isoformat()
    parent = "0x" + "00" * 32
    proposer_addr = senders[0]
    version = rule_era_height_version(height)
    block_hash = compute_block_hash(CHAIN, height, parent, ts, [t["tx_hash"] for t in txs], proposer_addr, "", "", "")
    blk = {
        "chain_id": CHAIN,
        "height": height,
        "hash": block_hash,
        "parent_hash": parent,
        "proposer": proposer_addr,
        "timestamp": ts,
        "tx_count": len(txs),
        "block_metadata": f'{{"state_transition_version": {version}}}',
        "signature": "",
        "transactions": txs,
    }
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    res = sync.import_block(blk, transactions=txs, skip_state_root_validation=True)
    assert res.accepted, f"the follower import must complete — pre-fix the commit cascade killed it: {res.reason}"
    with Session(engine) as session:
        blocks = session.exec(select(Block).where(Block.chain_id == CHAIN)).all()
    assert len(blocks) == 2  # genesis + the imported large block


def test_p6_startup_warns_when_the_setting_exceeds_proven_capacity(tmp_path, caplog):
    """done-when 2: the setting can't silently exceed what the builder is
    proven to handle — the proposer warns at startup."""
    import logging

    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=10_000_000,
        max_txs_per_block=PROVEN_BUILDER_TX_CAPACITY + 1,
    )
    with caplog.at_level(logging.WARNING):
        PoAProposer(config=config, session_factory=lambda: None)
    assert any("exceeds the builder's proven capacity" in record.message for record in caplog.records)


def test_p7_no_warning_at_or_below_proven_capacity(tmp_path, caplog):
    import logging

    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=10_000_000,
        max_txs_per_block=PROVEN_BUILDER_TX_CAPACITY,
    )
    with caplog.at_level(logging.WARNING):
        PoAProposer(config=config, session_factory=lambda: None)
    assert not any("exceeds the builder's proven capacity" in record.message for record in caplog.records)
