"""Focused pins for the quorum commit checkpoint helper (#4999)."""

from __future__ import annotations

import copy
import json

import pytest

from aitbc_chain.consensus.quorum_commit_checkpoint import (
    _VERSION,
    QuorumCheckpointError,
    QuorumCommitCheckpoint,
)

CHAIN_ID = "test-chain-4999"


def make_envelope(**overrides):
    envelope = {
        "chain_id": CHAIN_ID,
        "height": 100,
        "hash": "0xaaaa",
        "parent_hash": "0xbbbb",
        "timestamp": "2026-12-22T00:00:00Z",
        "proposer": "0xproposer",
        "signature": "0xsig",
        "block_metadata": "0xmeta",
        "round": 0,
        "transactions": [
            {"tx_hash": "0xtx1", "body": {"amount": 1}},
            {"tx_hash": "0xtx2", "body": {"amount": 2}},
        ],
        "tx_count": 2,
        "extra_field": {"nested": [1, 2, 3]},
    }
    envelope.update(overrides)
    return envelope


def make_checkpoint(tmp_path) -> QuorumCommitCheckpoint:
    return QuorumCommitCheckpoint(tmp_path / "checkpoint.json", CHAIN_ID)


def read_document(tmp_path):
    return json.loads((tmp_path / "checkpoint.json").read_text(encoding="utf-8"))


def test_save_load_roundtrip_preserves_all_fields(tmp_path):
    cp = make_checkpoint(tmp_path)
    envelope = make_envelope()
    cp.save(envelope)
    fresh = make_checkpoint(tmp_path)
    fresh.load()
    assert fresh.pending() == envelope


def test_save_deep_copies_body_mutation_does_not_leak(tmp_path):
    cp = make_checkpoint(tmp_path)
    envelope = make_envelope()
    cp.save(envelope)
    envelope["transactions"][0]["body"]["amount"] = 999
    envelope["extra_field"]["nested"].append(4)
    assert cp.pending()["transactions"][0]["body"]["amount"] == 1
    assert cp.pending()["extra_field"]["nested"] == [1, 2, 3]


def test_pending_returns_detached_copy(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    returned = cp.pending()
    returned["transactions"][0]["body"]["amount"] = 999
    returned["hash"] = "0xevil"
    assert cp.pending()["transactions"][0]["body"]["amount"] == 1
    assert cp.pending()["hash"] == "0xaaaa"


def test_pending_none_when_empty(tmp_path):
    assert make_checkpoint(tmp_path).pending() is None


def test_blocks_rival_only_exact_pending_height_and_different_hash(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope(height=100))
    assert cp.blocks_rival(100, "0xcccc") is True
    assert cp.blocks_rival(100, "0xaaaa") is False  # same hash is not a rival
    assert cp.blocks_rival(101, "0xcccc") is False  # different height is untouched
    empty = make_checkpoint(tmp_path)
    assert empty.blocks_rival(100, "0xcccc") is False


def test_durable_document_schema(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    document = read_document(tmp_path)
    assert document["version"] == _VERSION == 1
    assert document["pending"]["hash"] == "0xaaaa"
    assert set(document.keys()) == {"version", "pending"}


def test_identical_save_is_idempotent(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    cp.save(make_envelope())  # no error
    assert cp.pending()["hash"] == "0xaaaa"


def test_different_hash_same_height_cannot_replace(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope(hash="0xcccc"))
    assert cp.pending()["hash"] == "0xaaaa"


def test_different_height_cannot_replace(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope(height=101, hash="0xcccc"))
    assert cp.pending()["height"] == 100


def test_clear_writes_null_and_fresh_load_is_empty(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    cp.clear(height=100, block_hash="0xaaaa")
    assert cp.pending() is None
    document = read_document(tmp_path)
    assert document == {"version": 1, "pending": None}
    fresh = make_checkpoint(tmp_path)
    fresh.load()
    assert fresh.pending() is None
    assert fresh.blocks_rival(100, "0xcccc") is False


def test_clear_noop_when_nothing_pending(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.clear(height=100, block_hash="0xaaaa")  # must not raise
    assert not (tmp_path / "checkpoint.json").exists() or read_document(tmp_path)["pending"] is None


def test_clear_refuses_wrong_hash_or_height_and_retains_pending(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    with pytest.raises(QuorumCheckpointError):
        cp.clear(height=100, block_hash="0xcccc")
    with pytest.raises(QuorumCheckpointError):
        cp.clear(height=99, block_hash="0xaaaa")
    assert cp.pending()["hash"] == "0xaaaa"
    # durable record still holds the pending envelope
    assert read_document(tmp_path)["pending"]["hash"] == "0xaaaa"


def test_restart_after_save_recovers_pending(tmp_path):
    make_checkpoint(tmp_path).save(make_envelope())
    fresh = make_checkpoint(tmp_path)
    fresh.load()
    assert fresh.blocks_rival(100, "0xcccc") is True
    # and the recovered lock still refuses a rival replacement
    with pytest.raises(QuorumCheckpointError):
        fresh.save(make_envelope(hash="0xcccc"))


def test_missing_file_initial_load_allowed(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.load()  # no error
    assert cp.pending() is None


def test_missing_file_with_memory_lock_fails_closed(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    (tmp_path / "checkpoint.json").unlink()
    with pytest.raises(QuorumCheckpointError):
        cp.load()
    # live memory never reset
    assert cp.pending() is not None


def test_corrupt_checkpoint_fails_closed(tmp_path):
    (tmp_path / "checkpoint.json").write_text("not json{{{", encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_wrong_version_fails_closed(tmp_path):
    (tmp_path / "checkpoint.json").write_text(json.dumps({"version": 2, "pending": make_envelope()}), encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_wrong_chain_id_fails_closed(tmp_path):
    (tmp_path / "checkpoint.json").write_text(
        json.dumps({"version": 1, "pending": make_envelope(chain_id="other-chain")}),
        encoding="utf-8",
    )
    cp = make_checkpoint(tmp_path)
    with pytest.raises(QuorumCheckpointError):
        cp.load()
    assert cp.pending() is None


def test_load_error_never_resets_live_memory(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    (tmp_path / "checkpoint.json").write_text("garbage", encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        cp.load()
    assert cp.pending()["hash"] == "0xaaaa"


@pytest.mark.parametrize(
    "mutation",
    [
        pytest.param({"height": True}, id="bool-height"),
        pytest.param({"height": -1}, id="negative-height"),
        pytest.param({"height": "100"}, id="string-height"),
        pytest.param({"round": False}, id="bool-round"),
        pytest.param({"round": -1}, id="negative-round"),
        pytest.param({"tx_count": True}, id="bool-tx-count"),
        pytest.param({"tx_count": 1}, id="tx-count-mismatch"),
        pytest.param({"hash": ""}, id="empty-hash"),
        pytest.param({"hash": 123}, id="nonstring-hash"),
        pytest.param({"parent_hash": ""}, id="empty-parent-hash"),
        pytest.param({"timestamp": ""}, id="empty-timestamp"),
        pytest.param({"proposer": ""}, id="empty-proposer"),
        pytest.param({"signature": ""}, id="empty-signature"),
        pytest.param({"block_metadata": ""}, id="empty-block-metadata"),
        pytest.param({"transactions": {}}, id="transactions-not-list"),
        pytest.param({"transactions": [{"tx_hash": ""}]}, id="empty-tx-hash"),
        pytest.param({"transactions": [{"no_hash": 1}]}, id="missing-tx-hash"),
        pytest.param({"transactions": ["0xtx1"]}, id="tx-not-dict"),
    ],
)
def test_malformed_envelope_rejected_on_save(tmp_path, mutation):
    cp = make_checkpoint(tmp_path)
    envelope = make_envelope(**mutation)
    with pytest.raises(QuorumCheckpointError):
        cp.save(copy.deepcopy(envelope))
    assert cp.pending() is None


@pytest.mark.parametrize(
    "mutation",
    [
        pytest.param({"height": True}, id="bool-height"),
        pytest.param({"hash": ""}, id="empty-hash"),
        pytest.param({"tx_count": True}, id="bool-tx-count"),
    ],
)
def test_malformed_durable_envelope_fails_closed_on_load(tmp_path, mutation):
    (tmp_path / "checkpoint.json").write_text(
        json.dumps({"version": 1, "pending": make_envelope(**mutation)}), encoding="utf-8"
    )
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_missing_required_key_rejected(tmp_path):
    cp = make_checkpoint(tmp_path)
    envelope = make_envelope()
    del envelope["round"]
    with pytest.raises(QuorumCheckpointError):
        cp.save(envelope)


def test_injected_write_failure_keeps_in_process_refusal(tmp_path, monkeypatch):
    cp = make_checkpoint(tmp_path)
    monkeypatch.setattr(
        "aitbc_chain.consensus.quorum_commit_checkpoint.atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope())
    # disk failure must still leave the in-process refusal
    assert cp.pending() is not None
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope(hash="0xcccc"))
    assert cp.blocks_rival(100, "0xcccc") is True


def test_injected_write_failure_identical_save_retries_durability(tmp_path, monkeypatch):
    import aitbc_chain.consensus.quorum_commit_checkpoint as module

    cp = make_checkpoint(tmp_path)
    original = module.atomic_write_text
    monkeypatch.setattr(
        module,
        "atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope())
    monkeypatch.setattr(module, "atomic_write_text", original)
    cp.save(make_envelope())  # identical save retries durability
    assert read_document(tmp_path)["pending"]["hash"] == "0xaaaa"


def test_failed_clear_retains_pending_in_memory_and_on_disk(tmp_path, monkeypatch):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    monkeypatch.setattr(
        "aitbc_chain.consensus.quorum_commit_checkpoint.atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(QuorumCheckpointError):
        cp.clear(height=100, block_hash="0xaaaa")
    # memory retains pending because durability failed
    assert cp.pending()["hash"] == "0xaaaa"
    monkeypatch.undo()
    assert read_document(tmp_path)["pending"]["hash"] == "0xaaaa"


def test_envelope_shape_only_no_hash_interpretation(tmp_path):
    cp = make_checkpoint(tmp_path)
    # arbitrary nonempty strings pass; nothing interprets hash/signature
    cp.save(make_envelope(hash="not-a-hash", signature="not-a-sig"))
    assert cp.pending()["hash"] == "not-a-hash"


def test_load_rejects_document_missing_pending_key(tmp_path):
    (tmp_path / "checkpoint.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_load_rejects_document_with_extra_keys(tmp_path):
    (tmp_path / "checkpoint.json").write_text(json.dumps({"version": 1, "pending": None, "extra": 1}), encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_load_rejects_bool_version(tmp_path):
    (tmp_path / "checkpoint.json").write_text(json.dumps({"version": True, "pending": None}), encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_load_rejects_invalid_utf8(tmp_path):
    (tmp_path / "checkpoint.json").write_bytes(b"\xff\xfe{\x00not utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_load_rejects_non_finite_json_constant(tmp_path):
    (tmp_path / "checkpoint.json").write_text(
        '{"version": 1, "pending": null, "x": NaN}'.replace(', "x": NaN', ""),
        encoding="utf-8",
    )
    # baseline exact-keys document passes
    make_checkpoint(tmp_path).load()
    # a NaN-bearing document (schema-invalid anyway) must fail at the constant, never be accepted
    (tmp_path / "checkpoint.json").write_text('{"version": NaN, "pending": null}', encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        make_checkpoint(tmp_path).load()


def test_reload_valid_null_file_with_empty_memory_is_noop(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    cp.clear(height=100, block_hash="0xaaaa")
    cp.load()  # null record, empty memory — silent
    assert cp.pending() is None


def test_reload_valid_null_file_with_memory_lock_fails_closed(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    # a foreign writer cleared the durable record behind our back
    (tmp_path / "checkpoint.json").write_text(json.dumps({"version": 1, "pending": None}), encoding="utf-8")
    with pytest.raises(QuorumCheckpointError):
        cp.load()
    assert cp.pending() is not None  # live memory never dropped


def test_reload_rival_file_with_memory_lock_fails_closed(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    (tmp_path / "checkpoint.json").write_text(
        json.dumps({"version": 1, "pending": make_envelope(hash="0xcccc")}), encoding="utf-8"
    )
    with pytest.raises(QuorumCheckpointError):
        cp.load()
    assert cp.pending()["hash"] == "0xaaaa"


def test_reload_same_file_with_memory_lock_is_accepted(tmp_path):
    cp = make_checkpoint(tmp_path)
    cp.save(make_envelope())
    cp.load()  # identical record — no error
    assert cp.pending()["hash"] == "0xaaaa"


def test_save_unserializable_envelope_fails_but_keeps_memory_lock(tmp_path):
    cp = make_checkpoint(tmp_path)
    envelope = make_envelope()
    envelope["extra_field"] = {"nested": b"bytes-not-json"}
    with pytest.raises(QuorumCheckpointError):
        cp.save(envelope)
    # memory was armed before the write — the in-process refusal stands
    assert cp.pending() is not None
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope(hash="0xcccc"))


def test_failed_write_then_ensure_durable_repairs_and_survives_restart(tmp_path, monkeypatch):
    """#4999 durability-repair seam: a save whose fsync failed leaves the
    in-memory refusal armed with ``_needs_save`` owed; ``ensure_durable``
    writes the SAME envelope once the disk recovers, a healthy second call
    does not repeat the fsync, and a fresh object after restart loads it."""
    import aitbc_chain.consensus.quorum_commit_checkpoint as module

    cp = make_checkpoint(tmp_path)
    original = module.atomic_write_text
    monkeypatch.setattr(
        module,
        "atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(QuorumCheckpointError):
        cp.save(make_envelope())
    assert cp._needs_save is True
    # while the disk still fails the repair raises again — and stays owed
    with pytest.raises(QuorumCheckpointError):
        cp.ensure_durable()
    assert cp._needs_save is True

    monkeypatch.setattr(module, "atomic_write_text", original)
    cp.ensure_durable()
    assert cp._needs_save is False
    assert read_document(tmp_path)["pending"]["hash"] == "0xaaaa"

    # an uninterrupted healthy turn must not repeat the fsync
    writes = []
    monkeypatch.setattr(module, "atomic_write_text", lambda *a, **k: writes.append(1) or original(*a, **k))
    cp.ensure_durable()
    assert writes == []

    # restart: the repaired record loads exactly
    fresh = QuorumCommitCheckpoint(tmp_path / "checkpoint.json", CHAIN_ID)
    fresh.load()
    assert fresh.pending()["hash"] == "0xaaaa"
    assert fresh._needs_save is False
