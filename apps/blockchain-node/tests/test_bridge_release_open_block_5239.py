"""#5239 pins — a bridge release still waiting must never count as lost.

Pre-fix ``_maybe_redrive_rejected_release`` decided death from the chain's
transaction rows first: an old ``rejected`` row for the deterministic hash
made the credit "dead" no matter what the mempool carried — but the
re-drive resubmits under the SAME hash, so a live resubmission sits in the
mempool while the old row still says ``rejected`` (and flips that very row
back when it seals). Worse, even the mempool fallback read death from one
pass's absence: the proposer drains the pool to build a block, and inside
that window a live credit is invisible. Either misreading at the attempt
cap marks the transfer ``failed`` — terminal, shared-ledger mirrored — and
the sender can refund the source while the waiting release still seals and
pays the recipient: the double-pay this row exists to prevent (the exact
mirror of the refund-side #5059/#5229).

Fixes pinned here:

- liveness reads the mempool ALONE — a transaction row's state is
  meaningless for liveness under same-hash resubmission;
- first absence is never death: the pass records the chain height at the
  first absent observation and only treats the credit as dead when a later
  pass still finds it absent AND the chain head has advanced past that
  height — the seal/abort of the block the credit was drained into is the
  exact event that resolves the window, and the requeue is synchronous
  with it;
- a re-appearing mempool credit resets the proof — each absence must
  prove itself afresh;
- probe failure and an unreadable/advancing-less chain both fail toward
  alive — ``failed`` is terminal and refund-enabling, so uncertainty can
  never produce it;
- death, once proven, still re-drives under the same hash below the cap
  and exhausts to ``failed`` at the cap — the #4443 recovery is preserved.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlmodel import Session

from aitbc_chain.cross_chain.bridge import BridgeStatus, CrossChainBridge
from aitbc_chain.mempool import PendingTransaction
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import CrossChainTransfer

from .test_bridge_release_dedup_4430 import (
    TARGET,
    _locked_transfer,
    _seed_release_row,
)
from .test_bridge_release_redrive_4443 import (
    _FakeMempool,
    _record,
    _seed_chain_block,
    _unsealed_gauge,
)


def _seed_block(engine, chain_id: str, height: int) -> None:
    """Local alias of the shared #4443 height driver — drives the death-proof clock."""
    _seed_chain_block(engine, chain_id, height)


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


def _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool) -> str:
    """confirm_transfer on the block-scoped path; returns target_tx_hash."""
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: mempool)
    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)
    assert confirmed.status == BridgeStatus.confirmed
    return str(confirmed.target_tx_hash)


def _live_mempool_entry(tx_hash: str, transfer_id: str) -> PendingTransaction:
    return PendingTransaction(
        tx_hash=tx_hash,
        content={"type": "BRIDGE_RELEASE", "payload": {"transfer_id": transfer_id}},
        received_at=0.0,
        fee=0,
        size_bytes=1,
    )


def _set_attempts(engine, transfer_id: str, attempts: int) -> None:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None
        record.release_attempts = attempts
        record.release_last_attempt_at = datetime.now(UTC)
        session.add(record)
        session.commit()


def _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch):
    """The shared setup: locked, confirmed block-scoped, row rejected at apply,
    five attempts already spent — the audit's exact starting position."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    mempool = _FakeMempool()
    tx_hash = _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, mempool)
    assert mempool.added == [tx_hash]
    # The first broadcast died at apply; its row is the stale 'rejected' shadow.
    _seed_release_row(engine, transfer_id, tx_hash=tx_hash, block_height=None, status="rejected", value=5000)
    _set_attempts(engine, transfer_id, 5)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0)
    return transfer_id, tx_hash


class TestWaitingReleaseNeverCountsAsLost:
    def test_p1_audit_verbatim_waiting_release_stays_confirmed_then_completes(
        self, bridge, proposer_account, engine, monkeypatch
    ) -> None:
        """The audit's done-when verbatim: five spent attempts, an old rejected
        row, and the release WAITING in the mempool. The transfer must stay
        confirmed — and complete when the release seals."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        live = _FakeMempool(entries=[_live_mempool_entry(tx_hash, transfer_id)])
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        record = _record(engine, transfer_id)
        assert record.status == "confirmed", (
            f"a release waiting in the mempool must never count as lost — the old rejected row is a shadow "
            f"of the first broadcast, not evidence about the resubmission; got {record.status}"
        )
        assert live.added == [], "a live credit must not be re-driven"

        # The waiting release seals: the same row flips to confirmed with a
        # height — exactly what ``existing_tx_record`` does on seal.
        _seed_block(engine, TARGET, 42)
        with Session(engine) as session:
            from aitbc_chain.models import Transaction
            from sqlmodel import select

            row = session.exec(
                select(Transaction).where(Transaction.chain_id == TARGET, Transaction.tx_hash == tx_hash)
            ).first()
            assert row is not None
            row.status = "confirmed"
            row.block_height = 42
            session.add(row)
            session.commit()
        live.entries.clear()

        assert bridge._finalize_confirmed_transfers(TARGET) == 1
        assert _record(engine, transfer_id).status == "completed"

    def test_p2_open_block_window_is_not_death_but_proven_absence_is(
        self, bridge, proposer_account, engine, monkeypatch
    ) -> None:
        """Five attempts spent, mempool empty because the proposer drained the
        credit into the block being built. One pass's absence must not fail
        the transfer; absence persisting across a sealed block boundary must."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        empty = _FakeMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
        _seed_block(engine, TARGET, 100)

        # First absent pass — possibly inside the drain window: no death.
        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        record = _record(engine, transfer_id)
        assert record.status == "confirmed", (
            f"a single absent reading can be the block-building window — terminal failure from it is the "
            f"double-pay the audit describes; got {record.status}"
        )
        assert empty.added == [], "first absence must not even re-drive"

        # Same height again — still inside the possible window: no death.
        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        assert _record(engine, transfer_id).status == "confirmed"

        # The chain sealed a new block since the first absence: the window
        # resolved and the credit did not come back — NOW it is dead, and at
        # the attempt cap the transfer fails.
        _seed_block(engine, TARGET, 101)
        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        record = _record(engine, transfer_id)
        assert record.status == "failed", f"proven-lost release at the attempt cap must fail; got {record.status}"

    def test_p3_proven_death_still_redrives_below_the_cap(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """The #4443 recovery preserved: below the cap, proven death re-drives
        under the same hash — but never on the first absent pass."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        _set_attempts(engine, transfer_id, 1)
        empty = _FakeMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
        _seed_block(engine, TARGET, 100)

        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        assert empty.added == [], "first absence must not burn an attempt"
        assert _record(engine, transfer_id).release_attempts == 1

        _seed_block(engine, TARGET, 101)
        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        assert empty.added == [tx_hash], "proven death must re-drive the same deterministic hash"
        assert _record(engine, transfer_id).release_attempts == 2

    def test_p4_requeued_return_resets_the_proof(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """The drain window exactly: absent once (drained), back the next pass
        (requeued after the seal), then absent again later — the second
        absence is a NEW first absence and must prove itself afresh, even at
        the attempt cap."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        pool = _FakeMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: pool)
        _seed_block(engine, TARGET, 100)

        # Absence one — stamped, not death.
        bridge._finalize_confirmed_transfers(TARGET)
        assert _record(engine, transfer_id).status == "confirmed"
        # The block sealed and requeued the credit: it reappears.
        pool.entries.append(_live_mempool_entry(tx_hash, transfer_id))
        _seed_block(engine, TARGET, 101)
        bridge._finalize_confirmed_transfers(TARGET)
        assert _record(engine, transfer_id).status == "confirmed"
        # Drained again much later — the fresh absence must not inherit the
        # first proof, or every other drain window would be fatal.
        pool.entries.clear()
        _seed_block(engine, TARGET, 108)
        bridge._finalize_confirmed_transfers(TARGET)
        record = _record(engine, transfer_id)
        assert record.status == "confirmed", (
            f"a fresh absence must prove itself afresh — inheriting the old stamp makes every second "
            f"drain window fatal; got {record.status}"
        )
        # And it still proves out correctly when the window truly resolves.
        _seed_block(engine, TARGET, 109)
        bridge._finalize_confirmed_transfers(TARGET)
        assert _record(engine, transfer_id).status == "failed"


class TestFailTowardAlive:
    def test_p5_probe_failure_is_never_death(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """An unreadable mempool answers 'alive' — a terminal, refund-enabling
        verdict must never come from a broken probe."""

        class _BrokenMempool:
            def list_transactions(self, chain_id=None, *, limit=None):
                raise OSError("mempool store unreachable")

            def add(self, tx, chain_id=None, tx_hash=None):
                return tx_hash

        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        broken = _BrokenMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: broken)
        _seed_block(engine, TARGET, 100)

        for step in range(4):
            assert bridge._finalize_confirmed_transfers(TARGET) == 0
            _seed_block(engine, TARGET, 101 + step)
        assert _record(engine, transfer_id).status == "confirmed"

    def test_p6_height_never_advancing_is_never_death(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """A stalled chain can never prove death: the drained credit may still
        be inside the unsealed round, so the transfer must outwait the stall."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        empty = _FakeMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
        _seed_block(engine, TARGET, 100)

        for _ in range(4):
            assert bridge._finalize_confirmed_transfers(TARGET) == 0
        record = _record(engine, transfer_id)
        assert record.status == "confirmed", (
            f"no new block means no window resolution — death is unprovable through a stall; got {record.status}"
        )
        assert empty.added == []

    def test_p7_no_blocks_at_all_is_never_death(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """A chain with zero sealed blocks: nothing has ever drained, yet
        height is unreadable — the uncertainty direction must be alive."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        empty = _FakeMempool()
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)

        for _ in range(3):
            assert bridge._finalize_confirmed_transfers(TARGET) == 0
        assert _record(engine, transfer_id).status == "confirmed"


class TestControlsUnchanged:
    def test_c1_live_credit_never_redriven_even_at_cap(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """The mempool-present fast path: no re-drive, no attempt growth — the
        normal pre-seal window is undisturbed by the proof machinery."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        live = _FakeMempool(entries=[_live_mempool_entry(tx_hash, transfer_id)])
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

        for _ in range(3):
            assert bridge._finalize_confirmed_transfers(TARGET) == 0
        record = _record(engine, transfer_id)
        assert record.status == "confirmed"
        assert record.release_attempts == 5
        assert live.added == []

    def test_c2_gauge_still_counts_unsealed(self, bridge, proposer_account, engine, monkeypatch) -> None:
        """The stuck-transfer alert surface is undisturbed: a confirmed record
        with no sealed release still counts, whatever the death proof says."""
        transfer_id, tx_hash = _confirmed_block_scoped_record(bridge, proposer_account, engine, monkeypatch)
        live = _FakeMempool(entries=[_live_mempool_entry(tx_hash, transfer_id)])
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

        assert bridge._finalize_confirmed_transfers(TARGET) == 0
        assert _unsealed_gauge(TARGET) == 1.0
