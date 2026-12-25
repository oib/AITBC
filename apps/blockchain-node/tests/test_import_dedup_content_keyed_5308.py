"""#5308 — a refused broken copy must not poison the honest block's hash.

AUDIT-BN-DEDUP-BROKEN-COPY-1: the dedup memory keys on the hash declared in
the message. A corrupted copy of a block — same hash, mutated content — is
refused for a block-inherent (permanent) reason and the hash is remembered
for 300s; the honest block arriving after it drops as "already imported
(dedup)". One dishonest validator can race its copy in front of the honest
fan-out and keep nodes from taking the block through messages.

The fix keys the memory on the content: the fingerprint of the exact message
body. The same broken copy again dedups (done-when 2); a different body — the
honest block among them — reaches validation (done-when 1). Node-local
ingress policy, not consensus: no version gate.

Consumer pins drive the real ``SyncManager._import_block_deduped`` memory
(the #5276 harness shape); the e2e pin chains real validation — a tx_count-
mutated copy refuses permanently in the real importer, the honest block must
still import.
"""

import copy
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

from aitbc_chain.base_models import Block
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_manager import ChainSyncState, SyncManager
from aitbc_chain.sync_validator import ImportResult

CHAIN = "chain-x"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
HASH = "0x" + "aa" * 32


@pytest.fixture()
def sync_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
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
    return engine, factory


def _block(**over) -> dict[str, Any]:
    b: dict[str, Any] = {
        "height": 1,
        "hash": HASH,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": 0,
        "signature": "0x" + "11" * 65,
    }
    b.update(over)
    return b


def _bare_manager() -> SyncManager:
    """A SyncManager carrying exactly the dedup-memory state (the #5276
    harness shape) — the rest of the machinery is irrelevant to the memory."""
    mgr = object.__new__(SyncManager)
    mgr._seen_blocks = {}
    mgr._dedup_ttl = 300.0
    mgr._dedup_max_size = 1024
    mgr._island_monitor = None
    # production _handle_block_accepted is sync (returns the result); the
    # rejection path is async
    mgr._handle_block_accepted = lambda *a, **k: a[-1]
    mgr._handle_block_rejection = AsyncMock()
    return mgr


def _chain_sync_stub(results: list[ImportResult]) -> Any:
    class _Stub:
        def __init__(self):
            self.calls = 0

        def import_block(self, block_data, transactions=None, skip_state_root_validation=False):
            self.calls += 1
            return results[min(self.calls - 1, len(results) - 1)]

    return _Stub()


def _state() -> ChainSyncState:
    return ChainSyncState(chain_id=CHAIN)


def _permanent(reason: str) -> ImportResult:
    return ImportResult(accepted=False, height=1, block_hash=HASH, reason=reason, transient=False)


def _accepted() -> ImportResult:
    return ImportResult(accepted=True, height=1, block_hash=HASH, reason="imported")


# The audit's mutation families — every one keeps the declared hash while the
# body changes. Each tuple: (label, mutation).
MUTATIONS = [
    ("tx_count", {"tx_count": 5}),
    ("proposer", {"proposer": "0x" + "cc" * 20}),
    ("signature", {"signature": "0x" + "ff" * 65}),
    ("timestamp", {"timestamp": "2027-01-01T00:00:00+00:00"}),
    ("transactions-left-out", {"transactions": []}),
    ("state-root-field", {"state_root": "0x" + "dd" * 32}),
]


@pytest.mark.asyncio()
@pytest.mark.parametrize("label,over", MUTATIONS)
async def test_broken_copy_then_honest_block_reaches_importer(label, over):
    """Core pin, pre-fix red: the mutated copy is refused permanently, the
    honest block behind it — same declared hash, different body — must
    reach the importer, not die in the dedup memory."""
    mgr = _bare_manager()
    results = [_permanent(f"refused: {label}"), _accepted()]
    stub = _chain_sync_stub(results)
    broken = _block(**over)
    honest = _block()
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, broken, broken["hash"], "gossip")
    second = await mgr._import_block_deduped(state, stub, CHAIN, honest, honest["hash"], "gossip")
    assert stub.calls == 2, f"{label}: the honest block must reach the importer after a broken copy was refused"
    assert second.accepted is True


@pytest.mark.asyncio()
async def test_same_broken_copy_twice_still_dedups():
    """Done-when 2, green both ways: the exact same broken copy again must
    not be re-validated — the memory still dedups, just on content."""
    mgr = _bare_manager()
    results = [_permanent("refused: tx_count")]
    stub = _chain_sync_stub(results)
    broken = _block(tx_count=5)
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(broken), broken["hash"], "gossip")
    second = await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(broken), broken["hash"], "gossip")
    assert stub.calls == 1, "the same broken copy must stay deduped"
    assert second.accepted is False and "dedup" in (second.reason or "").lower()


@pytest.mark.asyncio()
async def test_honest_fanout_still_dedups():
    """Accepted-block control, green both ways: fan-out copies of a good
    block must not double-import."""
    mgr = _bare_manager()
    results = [_accepted()]
    stub = _chain_sync_stub(results)
    honest = _block()
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(honest), honest["hash"], "gossip")
    await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(honest), honest["hash"], "gossip")
    assert stub.calls == 1


@pytest.mark.asyncio()
async def test_two_distinct_broken_variants_each_validate():
    """Two differently-broken copies are different messages — each must be
    adjudicated. Pre-fix red: the second dies on the shared hash."""
    mgr = _bare_manager()
    results = [_permanent("refused: tx_count"), _permanent("refused: signature")]
    stub = _chain_sync_stub(results)
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, _block(tx_count=5), HASH, "gossip")
    await mgr._import_block_deduped(state, stub, CHAIN, _block(signature="0x" + "ff" * 65), HASH, "gossip")
    assert stub.calls == 2, "distinct broken variants must each reach the importer"


@pytest.mark.asyncio()
async def test_transient_classification_unchanged():
    """#5276 composition control, green both ways: transient failures still
    are not remembered at all — the content keying must not regress lane
    B's classification."""
    mgr = _bare_manager()
    results = [
        ImportResult(accepted=False, height=1, block_hash=HASH, reason="database is locked", transient=True),
        _accepted(),
    ]
    stub = _chain_sync_stub(results)
    block = _block()
    state = _state()
    await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(block), block["hash"], "gossip")
    await mgr._import_block_deduped(state, stub, CHAIN, copy.deepcopy(block), block["hash"], "gossip")
    assert stub.calls == 2, "transient failures must never be remembered"


@pytest.mark.asyncio()
async def test_e2e_real_validation_txcount_copy_then_honest_imports(sync_factory):
    """End-to-end with the real importer: a tx_count-mutated copy refuses
    permanently in real validation; the honest block behind it must import.
    Pre-fix red: the honest block never reaches validation — the result is
    the dedup drop."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    mgr = _bare_manager()
    state = _state()

    broken = _block(tx_count=5)
    r1 = await mgr._import_block_deduped(state, sync, CHAIN, broken, broken["hash"], "gossip")
    assert r1.accepted is False and "tx_count mismatch" in (r1.reason or ""), f"the copy must refuse for real: {r1.reason}"

    honest = _block()
    r2 = await mgr._import_block_deduped(state, sync, CHAIN, honest, honest["hash"], "gossip")
    assert r2.accepted is True, f"the honest block must import after the broken copy: {r2.reason}"
