"""#4999 — quorum commit recovery pipeline pins.

Drives the real proposer pipeline (``_patch_pipeline`` shape from
test_proposer_watchdog) with a quorum-evidence marker through the actual
``_run_gates_released`` capture: one drain/sign/gate round, a sqlite failure
at the commit seam, then recovery of the exact same hash — never a rival,
never a second signing round.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.consensus.quorum_commit_checkpoint import QuorumCommitCheckpoint
from aitbc_chain.sync_block_import import QuorumAppendResult

CHAIN = "recovery-4999"
PARENT_HASH = "0x" + "pa".ljust(64, "0")
BLOCK_HASH = "0x" + "aa" * 32
SIG = "0x" + "cd" * 65
TX1_HASH = "0x" + "5e" * 32
TX2_HASH = "0x" + "6f" * 32
ATTESTATIONS = [
    {"validator": "0x" + "22" * 20, "signature": "0x" + "ab" * 65, "header_hash": BLOCK_HASH},
    {"validator": "0x" + "33" * 20, "signature": "0x" + "bc" * 65, "header_hash": BLOCK_HASH},
    {"validator": "0x" + "44" * 20, "signature": "0x" + "cd" * 65, "header_hash": BLOCK_HASH},
]


def _tx_like(tx_hash: str, sender: str = "0x" + "11" * 20) -> SimpleNamespace:
    """A drained-mempool-shaped object: ``content`` is the full tx payload."""
    return SimpleNamespace(
        tx_hash=tx_hash,
        content={
            "from": sender,
            "to": "0x" + "99" * 20,
            "amount": 7,
            "fee": 1,
            "nonce": 0,
            "type": "TRANSFER",
            "chain_id": CHAIN,
            "payload": {},
        },
    )


@contextmanager
def _null_session():
    yield None


def _valid_block():
    block = SimpleNamespace()
    block.chain_id = CHAIN
    block.height = 1
    block.hash = BLOCK_HASH
    block.parent_hash = PARENT_HASH
    block.proposer = "0x" + "0" * 40
    block.timestamp = datetime.now(UTC)
    block.tx_count = 0
    block.state_root = "0x00"
    block.bridge_state_root = "0x00"
    block.aux_state_root = ""
    block.signature = SIG
    block.block_metadata = ""
    return block


@pytest.fixture
def proposer(tmp_path):
    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1000,
        max_txs_per_block=100,
    )
    p = PoAProposer(config=config, session_factory=_null_session)
    # explicit temp checkpoint — never the shared DATA_DIR record
    p._quorum_checkpoint = QuorumCommitCheckpoint(tmp_path / "pending_quorum_commit.json", CHAIN)
    p._logger = MagicMock()
    return p


@pytest.fixture
def pipeline(proposer, monkeypatch):
    """_patch_pipeline shape, with wire-valid values and spies. Returns the spy registry."""
    spies = {"sign": 0, "drain": 0, "gates": 0, "broadcasts": []}

    async def _passes_early_gates(*_a, **_k):
        return MagicMock()

    monkeypatch.setattr(proposer, "_passes_early_gates", _passes_early_gates)
    monkeypatch.setattr(
        proposer, "_resolve_proposal_head", lambda *_: (SimpleNamespace(timestamp=datetime.now(UTC)), 1, PARENT_HASH, 1)
    )
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "0" * 40, 0))

    def _collect(*_a, **k):
        spies["drain"] += 1
        return ([], {}, {}, set(), [], [])

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect)
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_: ([], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (_valid_block(), BLOCK_HASH))

    def _sign(*_a):
        spies["sign"] += 1
        return SIG

    monkeypatch.setattr(proposer, "_sign_block_hash_for", _sign)

    async def _gates_with_quorum(
        session, block, block_hash, proposer_id, round_number, next_height, metadata_dict, transactions=None
    ):
        """Stands in for the post-collect gate verdict: quorum evidence accepted."""
        spies["gates"] += 1
        metadata_dict["attestations"] = list(ATTESTATIONS)
        metadata_dict["_quorum_commit_ready"] = True
        return True

    monkeypatch.setattr(proposer, "_run_consensus_gates", _gates_with_quorum)

    async def _broadcast_payload(payload):
        spies["broadcasts"].append(dict(payload))
        return True

    monkeypatch.setattr(proposer, "_broadcast_block_payload", _broadcast_payload)
    return spies


class _ScriptedSyncManager:
    """Sync-manager stand-in with scripted append outcomes; records every call."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    async def append_quorum_candidate(self, chain_id, envelope):
        self.calls.append(dict(envelope))
        return self._results.pop(0) if self._results else QuorumAppendResult(status="held", reason="script exhausted")

    def get_sync_status(self, chain_id):
        return {"gap": 0}


def _install_sync(proposer, monkeypatch, results):
    manager = _ScriptedSyncManager(results)
    proposer._sync_manager = manager

    async def _synced():
        return True

    monkeypatch.setattr(proposer, "_ensure_synced_before_proposal", _synced)
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_enabled", [False, True])
async def test_commit_loss_captures_then_recovers_exact_hash_off_valve(proposer, pipeline, monkeypatch, retry_enabled):
    """Commit-loss regression, #1298 pin OFF and ON: sqlite lock at the block
    write after quorum — the retry recovers the SAME hash/body/proof with no
    second drain/sign/gate round, whether or not the legacy same-hash retry
    feature flag is armed. The first drain carries a real tx-like object; a
    second collect would yield a DIFFERENT drain, so any re-collection is
    detectable in the captured body, not only in the drain counter."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "proposer_same_hash_retry_enabled", retry_enabled)

    drained = {"calls": 0}
    tx1 = _tx_like(TX1_HASH)
    tx2 = _tx_like(TX2_HASH)  # the alternative drain — must never be consumed

    def _collect(*_a, **k):
        drained["calls"] += 1
        pipeline["drain"] += 1
        return ([tx1] if drained["calls"] == 1 else [tx2], {}, {}, set(), [], [])

    monkeypatch.setattr(proposer, "_collect_proposal_txs", _collect)

    def _process(session, pending_txs, *args):
        return (list(pending_txs), set(), True)

    monkeypatch.setattr(proposer, "_process_proposal_txs", _process)

    def _assemble(*_a):
        block = _valid_block()
        block.tx_count = 1  # the real assembler stamps the processed count
        return block, BLOCK_HASH

    monkeypatch.setattr(proposer, "_assemble_proposal_block", _assemble)

    def _flaky_commit(*_a):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(proposer, "_commit_and_record_block", _flaky_commit)

    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block()

    # capture happened with the exact signed envelope — body, proof, header
    expected_txs = [{**tx1.content, "tx_hash": TX1_HASH}]
    pending = proposer._quorum_checkpoint.pending()
    assert pending is not None
    assert pending["hash"] == BLOCK_HASH
    assert pending["height"] == 1
    assert pending["parent_hash"] == PARENT_HASH
    assert pending["signature"] == SIG
    assert pending["round"] == 0
    assert pending["transactions"] == expected_txs
    assert pending["tx_count"] == 1
    captured_metadata = json.loads(pending["block_metadata"])
    assert captured_metadata["attestations"] == ATTESTATIONS
    assert "_quorum_commit_ready" not in captured_metadata  # reserved key never serializes
    # durable on disk too
    fresh = QuorumCommitCheckpoint(proposer._quorum_checkpoint.path, CHAIN)
    fresh.load()
    assert fresh.pending()["hash"] == BLOCK_HASH
    # exactly one drain/sign/gate round so far
    assert pipeline["drain"] == 1 and pipeline["sign"] == 1 and pipeline["gates"] == 1
    assert pipeline["broadcasts"] == []

    # --- recovery turn: the checkpoint outranks fresh proposal work ---
    manager = _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="committed", reason="ok")])
    result = await proposer._propose_block()
    assert result is True
    # no second drain/sign/gate round — only the recovery append ran; the
    # alternative drain (tx2) was never collected
    assert pipeline["drain"] == 1 and pipeline["sign"] == 1 and pipeline["gates"] == 1
    assert len(manager.calls) == 1
    # exact equality of the recovered candidate: proof, body and header
    candidate = manager.calls[0]
    assert candidate["hash"] == BLOCK_HASH
    assert candidate["parent_hash"] == PARENT_HASH
    assert candidate["signature"] == SIG
    assert candidate["transactions"] == expected_txs
    assert json.loads(candidate["block_metadata"])["attestations"] == ATTESTATIONS
    # the original payload was published once, without the local round
    assert len(pipeline["broadcasts"]) == 1
    published = pipeline["broadcasts"][0]
    assert "round" not in published
    assert published["hash"] == BLOCK_HASH
    assert published["signature"] == SIG
    assert published["transactions"] == expected_txs
    assert published["block_metadata"] == pending["block_metadata"]  # byte-identical proof serialization
    # checkpoint retired
    assert proposer._quorum_checkpoint.pending() is None
    assert proposer._same_hash_retry is None


@pytest.mark.asyncio
async def test_capture_precedes_gate_release_finish_on_valve(proposer, pipeline, monkeypatch):
    """Valve ON: the checkpoint write is ordered BEFORE the post-gates
    re-apply/commit boundary — a re-apply failure must find it durable."""
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "proposer_release_write_lock_during_gates", True)
    monkeypatch.setattr(proposer, "_commit_and_record_block", lambda *_: True)
    order = []

    real_save = proposer._quorum_checkpoint.save

    def _save_spy(envelope):
        order.append("save")
        return real_save(envelope)

    monkeypatch.setattr(proposer._quorum_checkpoint, "save", _save_spy)
    real_finish = proposer._gate_release_finish

    def _finish_spy(*a, **k):
        order.append("finish")
        # session is None in this fixture: the real finish returns ok at once
        return real_finish(*a, **k)

    monkeypatch.setattr(proposer, "_gate_release_finish", _finish_spy)

    result = await proposer._propose_block()
    assert result is True
    assert order == ["save", "finish"]
    # normal commit cleared the checkpoint again
    assert proposer._quorum_checkpoint.pending() is None


@pytest.mark.asyncio
async def test_abort_verdict_with_pending_checkpoint_requeues_without_rejection_persistence(proposer, pipeline, monkeypatch):
    """ON reapply failure boundary: verdict abort + held checkpoint — every
    drain returns unresolved, no rival work, checkpoint survives."""
    monkeypatch.setattr(proposer, "_gate_release_finish", lambda *a, **k: "abort")
    requeues = []

    import aitbc_chain.consensus.poa as poa_mod

    real_requeue = poa_mod._requeue_unsealed_txs

    def _requeue_spy(mempool, chain_id, pending_txs, rejected_txs, mempool_hashes, logger, **kw):
        requeues.append({"rejected_passed": list(rejected_txs)})
        return real_requeue(mempool, chain_id, pending_txs, rejected_txs, mempool_hashes, logger, **kw)

    monkeypatch.setattr(poa_mod, "_requeue_unsealed_txs", _requeue_spy)
    persist_calls = []
    monkeypatch.setattr(proposer, "_persist_rejections_after_abort", lambda *a, **k: persist_calls.append(1))

    result = await proposer._propose_block()
    assert result is False
    assert proposer._quorum_checkpoint.pending() is not None
    # rejection outcome unresolved: empty rejected list passed, no standalone persist
    assert requeues and all(r["rejected_passed"] == [] for r in requeues)
    assert persist_calls == []


@pytest.mark.asyncio
async def test_held_recovery_keeps_checkpoint_then_later_turn_commits(proposer, pipeline, monkeypatch):
    # seed the checkpoint directly as if a crashed iteration had captured it
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)

    manager = _install_sync(
        proposer,
        monkeypatch,
        [
            QuorumAppendResult(status="held", reason="parent is not the current tip"),
            QuorumAppendResult(status="committed", reason="ok"),
        ],
    )
    # first turn: held — no clear, no publish, no fresh signing
    assert await proposer._propose_block() is False
    assert proposer._quorum_checkpoint.pending() is not None
    assert pipeline["broadcasts"] == []
    assert pipeline["sign"] == 0 and pipeline["drain"] == 0 and pipeline["gates"] == 0
    # later turn: commits
    assert await proposer._propose_block() is True
    assert len(manager.calls) == 2
    assert proposer._quorum_checkpoint.pending() is None
    assert len(pipeline["broadcasts"]) == 1
    assert pipeline["sign"] == 0  # never re-signed


@pytest.mark.asyncio
async def test_restart_reloads_checkpoint_and_recovers_without_fresh_gates(proposer, pipeline, monkeypatch, tmp_path):
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 3,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    # simulate restart: fresh checkpoint object loading the durable record
    restarted = QuorumCommitCheckpoint(proposer._quorum_checkpoint.path, CHAIN)
    restarted.load()
    assert restarted.pending()["hash"] == BLOCK_HASH
    proposer._quorum_checkpoint = restarted

    _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="committed", reason="ok")])
    assert await proposer._propose_block() is True
    assert pipeline["gates"] == 0 and pipeline["sign"] == 0
    assert len(pipeline["broadcasts"]) == 1
    # the recovered publish carries no local round even though one was checkpointed
    assert "round" not in pipeline["broadcasts"][0]


@pytest.mark.asyncio
async def test_already_sealed_clears_without_rebroadcast(proposer, pipeline, monkeypatch):
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="already_sealed", reason="dup")])
    assert await proposer._propose_block() is True
    assert pipeline["broadcasts"] == []  # no second wire copy for a durable duplicate
    assert proposer._quorum_checkpoint.pending() is None


@pytest.mark.asyncio
async def test_height_resolved_retires_without_broadcast_and_returns_false(proposer, pipeline, monkeypatch):
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="height_resolved", reason="consumed")])
    assert await proposer._propose_block() is False
    assert pipeline["broadcasts"] == []
    assert proposer._quorum_checkpoint.pending() is None
    # the legacy same-hash pin is retired with the recovery, #1298 on or off
    assert proposer._same_hash_retry is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_enabled", [False, True])
async def test_same_hash_retry_pin_retired_1298_off_on(proposer, pipeline, monkeypatch, retry_enabled):
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "proposer_same_hash_retry_enabled", retry_enabled)
    proposer._same_hash_retry = (1, PARENT_HASH, datetime.now(UTC), 0.0, ())
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="committed", reason="ok")])
    assert await proposer._propose_block() is True
    assert proposer._same_hash_retry is None


@pytest.mark.asyncio
async def test_no_quorum_evidence_no_capture(proposer, monkeypatch):
    """Gates pass without quorum evidence (standalone): nothing is checkpointed."""

    async def _passes_early_gates(*_a, **_k):
        return MagicMock()

    monkeypatch.setattr(proposer, "_passes_early_gates", _passes_early_gates)
    monkeypatch.setattr(
        proposer, "_resolve_proposal_head", lambda *_: (SimpleNamespace(timestamp=datetime.now(UTC)), 1, PARENT_HASH, 1)
    )
    monkeypatch.setattr(proposer, "_select_round_proposer", lambda *_: ("0x" + "0" * 40, 0))
    monkeypatch.setattr(proposer, "_collect_proposal_txs", lambda *_, **__: ([], {}, {}, set(), [], []))
    monkeypatch.setattr(proposer, "_process_proposal_txs", lambda *_: ([], set(), True))
    monkeypatch.setattr(proposer, "_reject_if_all_invalid", lambda *_: False)
    monkeypatch.setattr(proposer, "_assemble_proposal_block", lambda *_: (_valid_block(), BLOCK_HASH))
    monkeypatch.setattr(proposer, "_sign_block_hash_for", lambda *_: SIG)

    async def _gates_no_quorum(*_a, **_k):
        return True  # no marker — e.g. standalone mode

    monkeypatch.setattr(proposer, "_run_consensus_gates", _gates_no_quorum)
    monkeypatch.setattr(proposer, "_commit_and_record_block", lambda *_: True)

    async def _broadcast_payload(payload):
        return True

    monkeypatch.setattr(proposer, "_broadcast_block_payload", _broadcast_payload)

    assert await proposer._propose_block() is True
    assert proposer._quorum_checkpoint.pending() is None
    assert (
        not proposer._quorum_checkpoint.path.exists()
        or json.loads(proposer._quorum_checkpoint.path.read_text())["pending"] is None
    )


@pytest.mark.asyncio
async def test_interrupted_publish_keeps_checkpoint(proposer, pipeline, monkeypatch):
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="committed", reason="ok")])

    async def _failing_publish(payload):
        return False  # stop event fired mid-broadcast

    monkeypatch.setattr(proposer, "_broadcast_block_payload", _failing_publish)
    assert await proposer._propose_block() is False
    # durable duplicate is recognized next iteration instead of re-broadcast
    assert proposer._quorum_checkpoint.pending() is not None


@pytest.mark.asyncio
async def test_no_sync_manager_loudly_holds(proposer, pipeline, monkeypatch):
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)
    proposer._sync_manager = None
    assert await proposer._propose_block() is False
    assert pipeline["gates"] == 0 and pipeline["sign"] == 0  # no fallback signing
    assert proposer._quorum_checkpoint.pending() is not None


@pytest.mark.asyncio
async def test_sqlite_lock_error_bubbles_to_watchdog_retry(proposer, pipeline, monkeypatch):
    """A lock error out of the recovery append is not converted into a held
    or a fresh proposal — it propagates so the bounded #4986 retry re-enters
    the same recovery branch."""
    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    proposer._quorum_checkpoint.save(envelope)

    class _LockingManager:
        async def append_quorum_candidate(self, chain_id, env):
            raise sqlite3.OperationalError("database is locked")

        def get_sync_status(self, chain_id):
            return {"gap": 0}

    proposer._sync_manager = _LockingManager()

    async def _synced():
        return True

    monkeypatch.setattr(proposer, "_ensure_synced_before_proposal", _synced)
    with pytest.raises(sqlite3.OperationalError):
        await proposer._propose_block()
    assert proposer._quorum_checkpoint.pending() is not None
    assert pipeline["sign"] == 0


@pytest.mark.asyncio
async def test_attestation_listener_refuses_rival_pre_sign_and_early():
    """#4999 pre-sign refusal: the pending-quorum oracle blocks a rival both
    at request intake (before any journal work) and at the last pre-sign line."""
    from aitbc_chain.consensus.remote_attestation import RemoteAttestationService

    service = RemoteAttestationService(CHAIN, {}, session_factory=_null_session)
    checkpoint = QuorumCommitCheckpoint.__new__(QuorumCommitCheckpoint)
    checkpoint._pending = {"height": 7, "hash": "0x" + "aa" * 32}
    service._pending_quorum_blocks_rival = checkpoint.blocks_rival

    # early intake refusal: fields parse fine, but the oracle refuses before
    # any round-gate/journal work runs
    calls = []
    service._attest_request_fields = lambda request: ({"height": 7}, "0xproposer", 7, "0x" + "bb" * 32, 0.0)
    service._refuse_stale_header = lambda *a: calls.append("stale_check") or False
    await service._handle_request({"height": 7})
    assert calls == []  # returned before the stale-header gate and everything after it

    # same-hash requests are NOT refused by the oracle
    service._attest_request_fields = lambda request: ({"height": 7}, "0xproposer", 7, "0x" + "aa" * 32, 0.0)
    service._refuse_stale_header = lambda *a: calls.append("stale_check") or True
    await service._handle_request({"height": 7})
    assert calls == ["stale_check"]  # passed the oracle, stopped at the ordinary gate


@pytest.mark.asyncio
async def test_pre_sign_refusal_inside_attest_for_key(monkeypatch):
    """The last-line refusal in _attest_for_key: even after the journal
    admits the vote, no signature is minted for a rival."""
    from aitbc_chain.config import settings
    from aitbc_chain.consensus.remote_attestation import RemoteAttestationService

    monkeypatch.setattr(settings, "vote_journal_enabled", True)

    service = RemoteAttestationService(CHAIN, {"0x" + "11" * 20: "0key"}, session_factory=_null_session)
    checkpoint = QuorumCommitCheckpoint.__new__(QuorumCommitCheckpoint)
    checkpoint._pending = {"height": 7, "hash": "0x" + "aa" * 32}
    service._pending_quorum_blocks_rival = checkpoint.blocks_rival

    ctx = SimpleNamespace(
        proposer="0xproposer",
        validator_set=set(),
        height_int=7,
        header_hash="0x" + "bb" * 32,
        request_round=None,
        request_cert=None,
        lock_minted=True,
        header={},
        round_lock=False,
    )
    journal_calls = []

    async def _journal_refuses(*a, **k):
        journal_calls.append(1)
        return False

    service._journal_refuses = _journal_refuses
    signed = await service._attest_for_key(ctx, "0x" + "22" * 20, object())
    assert signed is False
    # the oracle fired AFTER the journal gate — the ordering is the pin
    assert journal_calls == [1]


@pytest.mark.asyncio
async def test_abandon_tick_skips_checkpoint_held_records(tmp_path, monkeypatch):
    """No abandon re-announce and no orphan retract for the checkpointed hash."""
    from aitbc_chain.consensus import abandon as abandon_mod
    from aitbc_chain.consensus import poa_journal as journal_mod

    monkeypatch.setattr(abandon_mod, "liveness_enabled", lambda: True)

    p = object.__new__(PoAProposer)
    p._logger = MagicMock()
    p._config = SimpleNamespace(chain_id=CHAIN)
    p._validator_keys = {}
    # explicit checkpoint on the stub — the skip is exercised deliberately,
    # not suppressed by a getattr fallback
    p._quorum_checkpoint = QuorumCommitCheckpoint(tmp_path / "cp.json", CHAIN)
    envelope = {
        "chain_id": CHAIN,
        "height": 5,
        "hash": "0x" + "aa" * 32,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    p._quorum_checkpoint.save(envelope)

    sent = []

    async def _send(chain_id, keys, logger, height, block_hash, proposer_id, round_number=None):
        sent.append((height, block_hash))
        return True

    monkeypatch.setattr(journal_mod, "_send_abandon", _send)

    class _Ledger:
        def due(self, tip, every, now):
            return [
                (5, "0x" + "aa" * 32, 0, "0xprop"),  # checkpoint-held: skipped
                (6, "0x" + "ee" * 32, 0, "0xprop"),  # ordinary: re-announced
            ]

        def mark_sent(self, *a):
            pass

        def record(self, *a):
            pass

    p._abandon_ledger = _Ledger()
    p._abandon_orphans_done = True
    await p._abandon_liveness_tick(4)
    assert sent == [(6, "0x" + "ee" * 32)]


def test_orphan_recovery_skips_checkpoint_held_records(tmp_path, monkeypatch):
    from aitbc_chain.consensus import poa_journal as journal_mod

    p = object.__new__(PoAProposer)
    p._logger = MagicMock()
    p._config = SimpleNamespace(chain_id=CHAIN)
    p._validator_keys = {"0xval": "0key"}
    p._quorum_checkpoint = QuorumCommitCheckpoint(tmp_path / "cp.json", CHAIN)
    envelope = {
        "chain_id": CHAIN,
        "height": 5,
        "hash": "0x" + "aa" * 32,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    p._quorum_checkpoint.save(envelope)

    retracts = []
    records = []

    class _Rec:
        def __init__(self, height, block_hash):
            self.height = height
            self.block_hash = block_hash
            self.round = 0

    class _Journal:
        def proposals_above(self, address, tip):
            return [_Rec(5, "0x" + "aa" * 32), _Rec(6, "0x" + "ee" * 32)]

        def retract(self, height, address, block_hash):
            retracts.append((height, block_hash))

    class _Ledger:
        def record(self, height, block_hash, round_number, proposer, when):
            records.append((height, block_hash))

    monkeypatch.setattr(journal_mod, "get_vote_journal", lambda chain_id: _Journal())
    p._abandon_ledger = _Ledger()
    p._recover_orphaned_proposals(4)
    # the checkpoint-held record is neither retracted nor owed an abandon
    assert (5, "0x" + "aa" * 32) not in retracts
    assert (5, "0x" + "aa" * 32) not in records
    assert (6, "0x" + "ee" * 32) in retracts
    assert (6, "0x" + "ee" * 32) in records


# ---------- #4999 quorum-evidence marker: only a real attestation quorum arms it ----------


class _MultiValidatorStub:
    def __init__(self, participants):
        self._participants = participants

    def get_consensus_participants(self):
        return list(self._participants)


def _attestation_gate_proposer(proposer, monkeypatch, attestation_count: int, *, min_attestations: int = 3):
    """Wire a real ``_collect_and_gate_attestations`` run: multi-validator
    stub, mocked collection, effective floor pinned at ``min_attestations``."""
    from aitbc_chain.config import settings
    from unittest.mock import AsyncMock

    monkeypatch.setattr(settings, "multi_validator_min_attestations", min_attestations)
    proposer._pbft_consensus = None
    proposer._multi_validator = _MultiValidatorStub(["0x" + "22" * 20, "0x" + "33" * 20, "0x" + "44" * 20, "0x" + "55" * 20])
    attestations = [
        {"validator": "0x" + str(i) * 2 * 20, "signature": "0x" + "ab" * 65, "header_hash": BLOCK_HASH}
        for i in range(attestation_count)
    ]
    monkeypatch.setattr(proposer, "_collect_attestations", AsyncMock(return_value=attestations))
    monkeypatch.setattr(proposer, "_effective_min_attestations", lambda *a, **k: min_attestations)
    monkeypatch.setattr(proposer, "_publish_abandon", AsyncMock(return_value=True))
    return attestations


@pytest.mark.asyncio
async def test_attestation_quorum_at_minimum_sets_marker(proposer, monkeypatch):
    attestations = _attestation_gate_proposer(proposer, monkeypatch, 3, min_attestations=3)
    metadata: dict = {}
    passed = await proposer._collect_and_gate_attestations(
        _valid_block(), BLOCK_HASH, metadata, transactions=[], round_number=0
    )
    assert passed is True
    assert metadata["_quorum_commit_ready"] is True
    assert metadata["attestations"] == attestations


@pytest.mark.asyncio
async def test_attestations_below_minimum_never_mark(proposer, monkeypatch):
    _attestation_gate_proposer(proposer, monkeypatch, 2, min_attestations=3)
    metadata: dict = {}
    passed = await proposer._collect_and_gate_attestations(
        _valid_block(), BLOCK_HASH, metadata, transactions=[], round_number=0
    )
    assert passed is False
    assert "_quorum_commit_ready" not in metadata
    proposer._publish_abandon.assert_awaited_once()


@pytest.mark.asyncio
async def test_zero_attestations_never_mark(proposer, monkeypatch):
    _attestation_gate_proposer(proposer, monkeypatch, 0, min_attestations=3)
    metadata: dict = {}
    passed = await proposer._collect_and_gate_attestations(
        _valid_block(), BLOCK_HASH, metadata, transactions=[], round_number=0
    )
    assert passed is False
    assert "_quorum_commit_ready" not in metadata


@pytest.mark.asyncio
async def test_no_required_proof_passes_without_marker(proposer, monkeypatch):
    """Standalone/no-minimum configuration: the gate passes but no quorum
    evidence exists — the checkpoint must NOT arm for an unrecoverable proof."""
    proposer._pbft_consensus = None
    proposer._multi_validator = None
    metadata: dict = {}
    passed = await proposer._collect_and_gate_attestations(
        _valid_block(), BLOCK_HASH, metadata, transactions=[], round_number=0
    )
    assert passed is True
    assert "_quorum_commit_ready" not in metadata
    assert "attestations" not in metadata


# ---------- #4999 PBFT: a pending quorum rival refuses before any signer call ----------


@pytest.mark.asyncio
async def test_pbft_pending_rival_refuses_prepare_and_commit_before_signer(monkeypatch):
    from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
    from aitbc_chain.consensus.pbft import PBFTConsensus, PBFTMessage, PBFTMessageType
    from aitbc.crypto.consensus_signing import sign_consensus_message

    key1 = "0x" + "01" * 32
    key2 = "0x" + "02" * 32
    key3 = "0x" + "03" * 32
    key4 = "0x" + "04" * 32
    from aitbc.crypto.crypto import derive_ethereum_address

    members = [derive_ethereum_address(k) for k in (key1, key2, key3, key4)]
    consensus = MultiValidatorPoA(CHAIN)
    for addr in members:
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    pbft = PBFTConsensus(consensus, private_key=key1, chain_id=CHAIN, local_validator=members[0])

    pinned = {"height": 9, "hash": "0x" + "aa" * 32}
    pbft._pending_quorum_blocks_rival = lambda height, block_hash: height == pinned["height"] and block_hash != pinned["hash"]

    sign_calls = []
    real_sign = pbft._sign_message

    def _sign_spy(message):
        sign_calls.append(message.message_type)
        return real_sign(message)

    monkeypatch.setattr(pbft, "_sign_message", _sign_spy)

    rival_hash = "0x" + "bb" * 32

    # --- prepare path: the local-validator decision refuses the rival ---
    digest = pbft.get_message_digest(rival_hash, 9, 0)
    pre_prepare = PBFTMessage(
        message_type=PBFTMessageType.PRE_PREPARE,
        sender=members[1],
        view_number=0,
        sequence_number=9,
        digest=digest,
        signature="",
        timestamp=0.0,
        block_hash=rival_hash,
    )
    decision = await pbft._local_prepare_decision(pre_prepare, "9:0", members[0])
    assert decision is False
    assert "9:0" not in pbft._local_prepared

    # --- commit path: a correctly signed prepare for the rival is refused
    # before the commit message is even built/signed ---
    prepare_data = {
        "message_type": "prepare",
        "sender": members[0],
        "view_number": 0,
        "sequence_number": 9,
        "digest": digest,
    }
    prepare_msg = PBFTMessage(
        message_type=PBFTMessageType.PREPARE,
        sender=members[0],
        view_number=0,
        sequence_number=9,
        digest=digest,
        signature=sign_consensus_message(prepare_data, key1),
        timestamp=0.0,
        block_hash=rival_hash,
    )
    committed = await pbft.commit_phase(members[0], prepare_msg)
    assert committed is False
    assert "9:0" not in pbft._local_committed
    # neither refusal path reached the signer
    assert sign_calls == []

    # --- control: the SAME hash as the checkpoint is not a rival ---
    same_digest = pbft.get_message_digest(pinned["hash"], 9, 0)
    pre_prepare_same = PBFTMessage(
        message_type=PBFTMessageType.PRE_PREPARE,
        sender=members[1],
        view_number=0,
        sequence_number=9,
        digest=same_digest,
        signature="",
        timestamp=0.0,
        block_hash=pinned["hash"],
    )
    decision_same = await pbft._local_prepare_decision(pre_prepare_same, "9:0", members[0])
    assert decision_same is None  # admitted to the prepare pipeline


# ---------- #4999 journal race: conflict gate suspends, checkpoint lands mid-await ----------


@pytest.mark.asyncio
async def test_journal_conflict_gate_race_refuses_before_durable_record(monkeypatch):
    """``_journal_conflict_gate`` can suspend in the peer-lookup/valve await.
    If the quorum checkpoint lands in that window, the pre-record guard must
    refuse BEFORE ``journal.record`` writes a durable rival vote."""
    from unittest.mock import AsyncMock

    from aitbc_chain.consensus import remote_attestation as ra_mod
    from aitbc_chain.consensus.remote_attestation import RemoteAttestationService

    service = RemoteAttestationService(CHAIN, {"0x" + "11" * 20: "0key"}, session_factory=_null_session)

    # oracle starts absent — no checkpoint — and flips DURING the gate await
    state = {"pending": None}
    service._pending_quorum_blocks_rival = lambda height, block_hash: (
        state["pending"] is not None and state["pending"]["height"] == height and state["pending"]["hash"] != block_hash
    )

    record_calls = []

    class _Rec:
        block_hash = "0x" + "cc" * 32

    class _Journal:
        def prune_below(self, *_a):
            pass

        def conflicting(self, height, address, header_hash):
            return [_Rec()]  # a conflict exists, so the gate runs

        def record(self, *args, **kwargs):
            record_calls.append(args)

    monkeypatch.setattr(ra_mod, "get_vote_journal", lambda chain_id: _Journal())

    async def _gate_flips_pending(height, header_hash, address, conflicts, request_cert):
        # the valve releases (no refusal) — but the checkpoint lands here,
        # inside the await window, before control returns to the caller
        state["pending"] = {"height": height, "hash": "0x" + "aa" * 32}
        return False, None

    service._journal_conflict_gate = AsyncMock(side_effect=_gate_flips_pending)

    refused = await service._journal_refuses(7, "0x" + "bb" * 32, "0x" + "11" * 20, "0xproposer", None)
    assert refused is True
    assert record_calls == []  # no durable rival journal record was ever written


@pytest.mark.asyncio
async def test_recovery_repairs_owed_checkpoint_write_before_any_append(proposer, pipeline, monkeypatch):
    """#4999 durability-repair at the recovery seam: a checkpoint whose save
    fsync failed holds the in-memory refusal, and the recovery turn must
    repair the durable record BEFORE the sync manager's append runs — while
    the write still fails there is no append at all."""
    import aitbc_chain.consensus.quorum_commit_checkpoint as cp_module

    envelope = {
        "chain_id": CHAIN,
        "height": 1,
        "hash": BLOCK_HASH,
        "parent_hash": PARENT_HASH,
        "timestamp": datetime.now(UTC).isoformat(),
        "proposer": "0x" + "0" * 40,
        "signature": SIG,
        "block_metadata": json.dumps({"state_transition_version": 1}),
        "round": 0,
        "transactions": [],
        "tx_count": 0,
    }
    # arm memory with an owed write, exactly like a crashed save fsync
    original_write = cp_module.atomic_write_text
    monkeypatch.setattr(
        cp_module,
        "atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    from aitbc_chain.consensus.quorum_commit_checkpoint import QuorumCheckpointError

    with pytest.raises(QuorumCheckpointError):
        proposer._quorum_checkpoint.save(envelope)
    assert proposer._quorum_checkpoint._needs_save is True

    manager = _install_sync(proposer, monkeypatch, [QuorumAppendResult(status="committed", reason="ok")])

    # while the disk still fails: recovery raises at the repair, no append
    with pytest.raises(QuorumCheckpointError):
        await proposer._propose_block()
    assert manager.calls == []
    assert pipeline["broadcasts"] == []

    # disk recovers: the SAME turn repairs first, then appends — ordering pinned
    order = []
    real_ensure = proposer._quorum_checkpoint.ensure_durable

    def _ensure_spy():
        order.append("ensure")
        return real_ensure()

    monkeypatch.setattr(proposer._quorum_checkpoint, "ensure_durable", _ensure_spy)
    monkeypatch.setattr(cp_module, "atomic_write_text", original_write)

    real_append = manager.append_quorum_candidate

    async def _append_spy(chain_id, env):
        order.append("append")
        return await real_append(chain_id, env)

    manager.append_quorum_candidate = _append_spy

    assert await proposer._propose_block() is True
    assert order == ["ensure", "append"]
    assert proposer._quorum_checkpoint.pending() is None
    assert len(pipeline["broadcasts"]) == 1
