"""#4443 pins — a confirmed bridge release that dies at apply must be re-driven.

Before this fix a ``confirmed`` ``CrossChainTransfer`` whose
``BRIDGE_RELEASE`` credit was rejected at apply (``status='rejected'`` row)
or lost entirely (mempool eviction, node restart) sat ``confirmed``
forever: the recipient was never paid, nothing retried, nothing alerted
(AUDIT-BRIDGE-CONFIRMED-RELEASE-REJECTED-NEVER-RETRIED-1).

Fixes pinned here:

- the finalizer re-submits the release credit under the same deterministic
  ``target_tx_hash`` when the credit is dead — ``mempool.add`` dedups by
  hash and ``_persist_rejected_txs`` flips a rejected row back on seal;
- re-drives are rate-limited (``bridge_release_redrive_interval_seconds``)
  and capped (``bridge_release_redrive_max_attempts``); exhaustion marks
  the record ``failed`` — terminal, source row still refundable;
- a credit still alive in the mempool (the normal pre-seal window) is NOT
  re-driven;
- the legacy (non-block-scoped) path is never re-driven — its balance was
  already moved at confirm time, a second submission would double-pay;
- a SEALED ``BRIDGE_RELEASE`` under a foreign hash completes the record
  and heals ``target_tx_hash`` (pre-#4430 records);
- ``bridge_transfers_confirmed_unsealed_<chain>`` counts confirmed records
  with no sealed release — the stuck-transfer alert surface.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlmodel import Session, select

from aitbc_chain.cross_chain.bridge import BridgeStatus, CrossChainBridge
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import CrossChainTransfer

from .test_bridge_release_dedup_4430 import (
    TARGET,
    _locked_transfer,
    _release_rows,
    _seed_release_row,
)


@pytest.fixture
def bridge(engine) -> CrossChainBridge:
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture
def proposer_account():
    from eth_account import Account as EthAccount

    return EthAccount.create()


@pytest.fixture(autouse=True)
def _chains():
    with (
        patch("aitbc_chain.config.settings.supported_chains", "chain-a,chain-b,chain-c,chain-empty"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics_registry.reset()
    yield
    metrics_registry.reset()


class _FakeMempool:
    """Captures mempool.add; serves a configurable pending set."""

    def __init__(self, entries: list | None = None) -> None:
        self.entries = list(entries or [])
        self.added: list = []

    def list_transactions(self, chain_id=None, *, limit=None):
        return self.entries

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash


def _deterministic_hash(transfer_id: str) -> str:
    return hashlib.sha256(f"{transfer_id}:{TARGET}".encode()).hexdigest()


def _seed_chain_block(engine, chain_id: str, height: int) -> None:
    """A sealed chain block at ``height`` — drives the #5239 absence-proof clock.

    Death is 'absent across a sealed block boundary' since #5239: the first
    absent pass only stamps the height, so harnesses asserting a re-drive or
    an exhaustion must seed one block, pass, then seed the next and pass
    again — the same two-beat shape the chain itself produces when a drained
    credit fails to seal.
    """
    from aitbc_chain.base_models import Block

    with Session(engine) as session:
        session.add(
            Block(
                chain_id=chain_id,
                height=height,
                hash="0x" + f"{height:064x}",
                parent_hash="0x" + "00" * 32,
                proposer="0xproposer",
            )
        )
        session.commit()


def _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool) -> str:
    """confirm_transfer on the block-scoped path; returns target_tx_hash."""
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: mempool)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)
    assert confirmed.status == BridgeStatus.confirmed
    return str(confirmed.target_tx_hash)


def _record(engine, transfer_id: str) -> CrossChainTransfer:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        return record


def _reject_release_row(engine, tx_hash: str, transfer_id: str) -> None:
    """Mark the release Transaction row refused at apply."""
    from aitbc_chain.models import Transaction

    with Session(engine) as session:
        row = session.exec(
            select(Transaction).where(
                Transaction.chain_id == TARGET,
                Transaction.tx_hash == tx_hash,
            )
        ).first()
        assert row is not None, "expected a preregistered release row to reject"
        row.status = "rejected"
        session.add(row)
        session.commit()


def test_rejected_release_is_redriven_under_same_hash(bridge, proposer_account, engine, monkeypatch) -> None:
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    mempool = _FakeMempool()
    tx_hash = _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool)
    assert mempool.added == [tx_hash]
    # The apply path refused the drained credit.
    _seed_release_row(engine, transfer_id, tx_hash=tx_hash, block_height=None, status="rejected")

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    # #5239 shape: the first absent pass only stamps the proof height; the
    # re-drive fires once absence outlives a sealed block boundary.
    _seed_chain_block(engine, TARGET, 100)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    _seed_chain_block(engine, TARGET, 101)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == [tx_hash]
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 1
    assert record.release_last_attempt_at is not None
    assert _unsealed_gauge(TARGET) == 1.0

    # A further pass inside the interval must not resubmit — and this pass
    # genuinely reaches the interval gate: the proof completes again across
    # the new block boundary, so only the spacing holds the resubmission.
    _seed_chain_block(engine, TARGET, 102)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == [tx_hash]
    assert _record(engine, transfer_id).release_attempts == 1


def test_redrive_stops_after_max_attempts_and_fails(bridge, proposer_account, engine, monkeypatch) -> None:
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    mempool = _FakeMempool()
    tx_hash = _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool)
    _seed_release_row(engine, transfer_id, tx_hash=tx_hash, block_height=None, status="rejected")

    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_max_attempts", 2)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0)
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        record.release_attempts = 2
        record.release_last_attempt_at = datetime.now(UTC)
        session.add(record)
        session.commit()

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    # #5239 shape: exhaustion likewise waits on the proven absence — one
    # pass stamps, the boundary-crossing pass fails the row.
    _seed_chain_block(engine, TARGET, 100)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert _record(engine, transfer_id).status == "confirmed"
    _seed_chain_block(engine, TARGET, 101)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    record = _record(engine, transfer_id)
    assert record.status == "failed"
    assert record.release_attempts == 2


def test_live_mempool_credit_is_not_redriven(bridge, proposer_account, engine, monkeypatch) -> None:
    """The normal pre-seal window: credit sits in the mempool, no Transaction
    row yet. It must NOT be treated as dead."""
    from aitbc_chain.mempool import PendingTransaction

    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    tx_hash = _deterministic_hash(transfer_id)
    live = _FakeMempool(
        entries=[
            PendingTransaction(
                tx_hash=tx_hash,
                content={"type": "BRIDGE_RELEASE", "payload": {"transfer_id": transfer_id}},
                received_at=0.0,
                fee=0,
                size_bytes=1,
            )
        ]
    )
    _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, live)
    live.added.clear()

    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert live.added == []
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 0
    assert _unsealed_gauge(TARGET) == 1.0


def test_legacy_path_rejected_release_is_not_redriven(bridge, proposer_account, engine, monkeypatch) -> None:
    """Legacy path already moved the balance at confirm — a second
    submission would double-pay, so the dead credit stays gauge-only."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)
    assert confirmed.status == BridgeStatus.confirmed
    _reject_release_row(engine, str(confirmed.target_tx_hash), transfer_id)

    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False)
    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 0
    assert _unsealed_gauge(TARGET) == 1.0


def test_sealed_foreign_hash_release_completes_and_heals(bridge, proposer_account, engine) -> None:
    """Pre-#4430 record: admitted credit sealed under a time-based hash that
    is NOT ``target_tx_hash``. The finalizer must find it by transfer_id,
    heal the pointer, and complete the record."""
    transfer_id, _proof = _locked_transfer(bridge, proposer_account, engine)
    foreign_hash = "0x" + "fe" * 32
    deterministic = _deterministic_hash(transfer_id)
    assert foreign_hash != deterministic
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        record.status = "confirmed"
        record.target_tx_hash = deterministic
        record.confirm_time = datetime.now(UTC)
        session.add(record)
        session.commit()
    _seed_release_row(engine, transfer_id, tx_hash=foreign_hash, block_height=11)

    assert bridge._finalize_confirmed_transfers(TARGET) == 1
    record = _record(engine, transfer_id)
    assert record.status == "completed"
    assert record.target_tx_hash == foreign_hash
    assert _unsealed_gauge(TARGET) == 0.0


def test_release_rows_still_deduped_after_redrive(bridge, proposer_account, engine, monkeypatch) -> None:
    """After a redrive the rejected row remains the only Transaction row —
    the resubmitted credit lives in the mempool until it seals, and a later
    confirm retry still dedups on transfer_id."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    mempool = _FakeMempool()
    tx_hash = _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool)
    _seed_release_row(engine, transfer_id, tx_hash=tx_hash, block_height=None, status="rejected")

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0)

    _seed_chain_block(engine, TARGET, 100)
    bridge._finalize_confirmed_transfers(TARGET)
    _seed_chain_block(engine, TARGET, 101)
    bridge._finalize_confirmed_transfers(TARGET)
    assert len(_release_rows(engine, transfer_id)) == 1
    # Second re-drive (interval elapsed, proof re-completed across the next
    # boundary) resubmits again — still one row, the mempool dedups by hash
    # so no second credit can form.
    _seed_chain_block(engine, TARGET, 102)
    bridge._finalize_confirmed_transfers(TARGET)
    _seed_chain_block(engine, TARGET, 103)
    bridge._finalize_confirmed_transfers(TARGET)
    assert redrive_mempool.added == [tx_hash, tx_hash]
    assert len(_release_rows(engine, transfer_id)) == 1


def test_confirm_stamps_block_scoped_release_path(bridge, proposer_account, engine, monkeypatch) -> None:
    """#4460: confirm records which release path it took — the re-drive
    guard keys on the record, not the chain's current mode."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    mempool = _FakeMempool()
    _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool)
    assert _record(engine, transfer_id).release_path == "block_scoped"


def test_confirm_stamps_legacy_release_path(bridge, proposer_account, engine) -> None:
    """#4460: the legacy confirm stamps 'legacy' — balance already moved."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        bridge.confirm_transfer(transfer_id, proof)
    assert _record(engine, transfer_id).release_path == "legacy"


def test_legacy_stamped_release_not_redriven_after_mode_switch(bridge, proposer_account, engine, monkeypatch) -> None:
    """#4460 auditor scenario: a record confirmed on the LEGACY path (balance
    already moved) is still 'confirmed' when its anchor row reads rejected —
    and the chain now runs block-scoped. The record's own release_path must
    keep it out of the re-drive; the old current-mode check would have
    re-driven it as a real credit and double-paid."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)  # legacy: fixture default
    assert _record(engine, transfer_id).release_path == "legacy"
    _reject_release_row(engine, str(confirmed.target_tx_hash), transfer_id)

    # The chain has since moved to block-scoped — exactly the auditor's gap.
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 0
    assert _unsealed_gauge(TARGET) == 1.0


def test_legacy_stamped_release_without_anchor_row_not_redriven(bridge, proposer_account, engine, monkeypatch) -> None:
    """#4460: the stamp alone must protect a legacy record whose anchor row
    is gone entirely (row absent + empty mempool reads 'dead' to the
    #4443 heuristic) — only ``release_path == 'legacy'`` stands between it
    and a double-pay."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)
    assert _record(engine, transfer_id).release_path == "legacy"
    # Anchor row lost (DB repair, partial restore) — nothing for the
    # value-0 fallback to see.
    from aitbc_chain.models import Transaction

    with Session(engine) as session:
        row = session.exec(
            select(Transaction).where(
                Transaction.chain_id == TARGET,
                Transaction.tx_hash == str(confirmed.target_tx_hash),
            )
        ).first()
        assert row is not None
        session.delete(row)
        session.commit()

    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 0


def test_unstamped_value0_anchor_not_redriven_under_block_scoped(bridge, proposer_account, engine, monkeypatch) -> None:
    """#4460: a pre-stamp (release_path NULL) legacy confirm is caught by the
    value-0 BRIDGE_RELEASE anchor row — the legacy signature, since
    block-scoped credits persist value=release_amount at apply."""
    transfer_id, _proof = _locked_transfer(bridge, proposer_account, engine)
    deterministic = _deterministic_hash(transfer_id)
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        record.status = "confirmed"
        record.target_tx_hash = deterministic
        record.confirm_time = datetime.now(UTC)
        # release_path deliberately left NULL — a pre-#4460 row.
        session.add(record)
        session.commit()
    _seed_release_row(engine, transfer_id, tx_hash=deterministic, block_height=None, status="rejected", value=0)

    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    record = _record(engine, transfer_id)
    assert record.status == "confirmed"
    assert record.release_attempts == 0


def test_unstamped_nonzero_anchor_still_redrives(bridge, proposer_account, engine, monkeypatch) -> None:
    """#4460 counterpart: a pre-stamp BLOCK-SCOPED record (rejected credit
    row carries value=release_amount, no legacy signature) must still be
    re-driven — the guard must not regress the #4443 feature for rows
    confirmed before the stamp existed."""
    transfer_id, _proof = _locked_transfer(bridge, proposer_account, engine)
    deterministic = _deterministic_hash(transfer_id)
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        record.status = "confirmed"
        record.target_tx_hash = deterministic
        record.confirm_time = datetime.now(UTC)
        session.add(record)
        session.commit()
    _seed_release_row(engine, transfer_id, tx_hash=deterministic, block_height=None, status="rejected", value=5000)

    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0)
    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    _seed_chain_block(engine, TARGET, 100)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == []
    _seed_chain_block(engine, TARGET, 101)
    assert bridge._finalize_confirmed_transfers(TARGET) == 0
    assert redrive_mempool.added == [deterministic]
    assert _record(engine, transfer_id).release_attempts == 1


def _unsealed_gauge(chain_id: str) -> float:
    safe = f"bridge_transfers_confirmed_unsealed_{chain_id}".replace("-", "_")
    for line in metrics_registry.render_prometheus().splitlines():
        if line.startswith(f"{safe} "):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"gauge {safe} not rendered")
