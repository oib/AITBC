"""#5271 pins — a sealed credit must never be given up, and a wrong give-up must heal.

The two gaps in the #5229/#5239 absence proof, both sides:

Gap 1 — the block lands during the check. The pass reads the sealed index
at pass start, probes the pool later, and reads the chain height last. A
refund/release that seals in between is invisible to the index, gone from
the pool, and the head has moved — death "proven" for a credit that is in
a block. Done-when 1: before a transfer is given up (or re-driven) the
blocks are read once more, after the pool and the height.

Gap 2 — two block attempts look like one absence (old pool setting): the
credit hides in drain windows across two attempts and never seals during
the proof, so the false give-up can still happen. Done-when 2 is the
backstop: a transfer that turns out to be in a block is corrected on a
later check — also from 'pending' (refund lane) or 'failed' (release lane).

The mid-check seal is scripted at the exact interleaving the audit
describes: the sealed Transaction row is written as a side effect of the
height read — after the pass-start index read and the pool probe — so only
a decision-point re-read can see it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlmodel import Session, select

from test_bridge_refund_proven_dead_5059 import (
    SOURCE,
    _FakeMempool,
    _get,
    _ledger_wire,
    _refund,
    _refund_hash,
    _seed,
    _set_attempts,
    _write_rejected_refund_row,
)

from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.models import Transaction


@pytest.fixture(autouse=True)
def _chains():
    from unittest.mock import patch as _p

    with (
        _p("aitbc_chain.config.settings.supported_chains", f"{SOURCE},chain-b"),
        _p("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True),
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_metrics():
    from aitbc_chain.metrics import metrics_registry

    metrics_registry.reset()
    yield
    metrics_registry.reset()


@pytest.fixture
def engine():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import create_engine

    from aitbc_chain.metadata import chain_metadata

    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(eng)
    yield eng
    chain_metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def bridge(engine):
    from aitbc_chain.cross_chain.bridge import CrossChainBridge

    return CrossChainBridge(lambda chain_id="": Session(engine))


@pytest.fixture
def keyed(monkeypatch):
    from eth_account import Account as EthAccount

    key = EthAccount.create().key.hex()
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", key)
    return key


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    _ledger_wire(monkeypatch)


def _seed_chain_block_local(engine, chain_id: str, height: int) -> None:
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


def _drive_to_refunding(bridge, engine, monkeypatch) -> None:
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    assert _get(engine).status == "refunding"


def _empty_pass_setup(monkeypatch):
    empty = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
    return empty


def _seal_refund_at_height_read(bridge, monkeypatch, engine) -> None:
    """Script the audit's exact interleaving: the refund's block lands DURING
    the check — the sealed row appears at the moment the chain height is read
    (after the pass-start index read and the pool probe), so only a
    decision-point re-read can see it."""
    real = CrossChainBridge._chain_head_height
    written = {"done": False}

    def _height_with_landing_block(session, chain_id):
        height = real(session, chain_id)
        if height is not None and height >= 101 and not written["done"]:
            written["done"] = True
            with Session(engine) as session_w:
                row = session_w.exec(select(Transaction).where(Transaction.tx_hash == _refund_hash())).first()
                assert row is not None, "the rejected artifact of the first try must exist"
                row.status = "confirmed"
                row.block_height = height
                session_w.add(row)
                session_w.commit()
        return height

    monkeypatch.setattr(CrossChainBridge, "_chain_head_height", staticmethod(_height_with_landing_block))


# ---------------------------------------------------------------------------
# Gap 1 — the block lands during the check (refund side)
# ---------------------------------------------------------------------------


def test_p1_refund_sealing_mid_check_is_never_redriven(bridge, engine, monkeypatch, keyed):
    """Below the cap: proven-death pass, but the refund sealed mid-check —
    the decision-point re-read must find it: no re-drive, and the row flips
    refunded on the truth."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    empty = _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)  # stamps the absence at 100
    assert _get(engine).status == "refunding"
    _seed_chain_block_local(engine, SOURCE, 101)
    _seal_refund_at_height_read(bridge, monkeypatch, engine)
    bridge._finalize_refunding_transfers(SOURCE)
    assert empty.added == [], "re-driving a sealed credit burns an attempt toward a false exhaustion"
    assert _get(engine).status == "refunded", (
        "the refund is in block 101 — acting on the stale pass-start read is the audit's exact case"
    )


def test_p2_refund_sealing_mid_check_at_the_cap_never_reopens(bridge, engine, monkeypatch, keyed):
    """The audit's verbatim case: attempts exhausted, the refund seals during
    the check — the row must end refunded, never pending."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)
    _seed_chain_block_local(engine, SOURCE, 101)
    _seal_refund_at_height_read(bridge, monkeypatch, engine)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "refunded", (
        "reopened to pending while the refund is sealed in block 101 — the claim lapses, "
        "the release lane slips in, both legs pay: the double-pay #5059 exists to prevent"
    )


# ---------------------------------------------------------------------------
# Gap 2 — correction from the false give-up (refund side)
# ---------------------------------------------------------------------------


def test_p3_false_pending_is_corrected_once_the_refund_seals(bridge, engine, monkeypatch, keyed):
    """The credit hides across two attempts and never seals during the proof —
    the false give-up can happen (old pool setting). The backstop: once the
    credit does seal, a later check corrects the row from pending."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)
    _seed_chain_block_local(engine, SOURCE, 101)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "pending", "the false give-up itself is still possible — the backstop corrects it"
    # the credit was alive all along — its block seals now (a foreign
    # validator's attempt finally carries it)
    with Session(engine) as session:
        row = session.exec(select(Transaction).where(Transaction.tx_hash == _refund_hash())).first()
        row.status = "confirmed"
        row.block_height = 101
        session.add(row)
        session.commit()
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "refunded", (
        "a transfer that turns out to be in a block must be corrected on a later check — "
        "'pending' here re-enables the release lane while the sender was already repaid"
    )


def test_p4_really_dead_refund_stays_pending(bridge, engine, monkeypatch, keyed):
    """Control: a credit that never seals is genuinely dead — the correction
    sweep must not manufacture evidence; pending is the honest terminal state."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)
    _seed_chain_block_local(engine, SOURCE, 101)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "pending"
    for _ in range(3):
        bridge._finalize_refunding_transfers(SOURCE)
        assert _get(engine).status == "pending", "no sealed refund exists — nothing may correct this row"


# ---------------------------------------------------------------------------
# Release side — mirror image through _finalize_confirmed_transfers
# ---------------------------------------------------------------------------

from .test_bridge_release_dedup_4430 import TARGET, _locked_transfer, _seed_release_row  # noqa: E402
from .test_bridge_release_redrive_4443 import _confirm_block_scoped, _record, _reject_release_row  # noqa: E402
from .test_bridge_release_redrive_4443 import _seed_chain_block as _seed_target_block  # noqa: E402


@pytest.fixture
def proposer_account():
    from eth_account import Account as EthAccount

    return EthAccount.create()


def _drive_to_confirmed(bridge, proposer_account, engine, monkeypatch, *, attempts: int = 0):
    """confirm block-scoped, reject the row at apply — the re-drive shape."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    tx_hash = _confirm_block_scoped(bridge, transfer_id, proof, monkeypatch, _FakeMempool())
    _seed_release_row(engine, transfer_id, tx_hash=tx_hash, block_height=None, status="rejected")
    _reject_release_row(engine, tx_hash, transfer_id)
    empty = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_interval_seconds", 0)
    if attempts:
        with Session(engine) as session:
            from aitbc_chain.models import CrossChainTransfer

            record = session.get(CrossChainTransfer, transfer_id)
            record.release_attempts = attempts
            record.release_last_attempt_at = datetime.now(UTC)
            session.add(record)
            session.commit()
    return transfer_id, tx_hash, empty


def _seal_release_at_height_read(monkeypatch, engine, tx_hash: str) -> None:
    """The release's block lands DURING the check — written at the height read."""
    real = CrossChainBridge._chain_head_height
    written = {"done": False}

    def _height_with_landing_block(session, chain_id):
        height = real(session, chain_id)
        if height is not None and height >= 101 and not written["done"]:
            written["done"] = True
            with Session(engine) as session_w:
                row = session_w.exec(
                    select(Transaction).where(Transaction.chain_id == TARGET, Transaction.tx_hash == tx_hash)
                ).first()
                assert row is not None
                row.status = "confirmed"
                row.block_height = height
                session_w.add(row)
                session_w.commit()
        return height

    monkeypatch.setattr(CrossChainBridge, "_chain_head_height", staticmethod(_height_with_landing_block))


def test_p5_release_sealing_mid_check_is_never_redriven(bridge, proposer_account, engine, monkeypatch):
    """Below the cap: the release seals during the check — the decision-point
    re-read must find it: no re-drive, the row completes on the truth."""
    transfer_id, tx_hash, empty = _drive_to_confirmed(bridge, proposer_account, engine, monkeypatch)
    empty.added.clear()
    _seed_target_block(engine, TARGET, 100)
    bridge._finalize_confirmed_transfers(TARGET)  # stamps the absence
    assert _record(engine, transfer_id).status == "confirmed"
    _seed_target_block(engine, TARGET, 101)
    _seal_release_at_height_read(monkeypatch, engine, tx_hash)
    bridge._finalize_confirmed_transfers(TARGET)
    assert empty.added == [], "re-driving a sealed credit double-pays if the resubmission ever lands"
    assert _record(engine, transfer_id).status == "completed", (
        "the release is in block 101 — the stale pass-start read must not rule"
    )


def test_p6_release_sealing_mid_check_at_the_cap_never_fails(bridge, proposer_account, engine, monkeypatch):
    """At exhaustion: the release seals during the check — the row must end
    completed, never failed. 'failed' re-enables the source refund — a refund
    for a release that was paid is the audit's exact double-pay."""
    transfer_id, tx_hash, _empty = _drive_to_confirmed(bridge, proposer_account, engine, monkeypatch, attempts=5)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_max_attempts", 5)
    _seed_target_block(engine, TARGET, 100)
    bridge._finalize_confirmed_transfers(TARGET)
    _seed_target_block(engine, TARGET, 101)
    _seal_release_at_height_read(monkeypatch, engine, tx_hash)
    bridge._finalize_confirmed_transfers(TARGET)
    assert _record(engine, transfer_id).status == "completed", (
        "failed while the release is sealed in block 101 — the source refund re-opens against a paid release"
    )


def test_p7_false_failed_is_corrected_once_the_release_seals(bridge, proposer_account, engine, monkeypatch):
    """The credit hides across two attempts (old pool setting) and the false
    give-up writes failed. Once the release does seal, a later check corrects
    the row — 'failed' may not stand against a sealed release."""
    transfer_id, tx_hash, _empty = _drive_to_confirmed(bridge, proposer_account, engine, monkeypatch, attempts=2)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_max_attempts", 2)
    _seed_target_block(engine, TARGET, 100)
    bridge._finalize_confirmed_transfers(TARGET)
    _seed_target_block(engine, TARGET, 101)
    bridge._finalize_confirmed_transfers(TARGET)
    assert _record(engine, transfer_id).status == "failed", (
        "the false give-up itself is still possible — the backstop corrects it"
    )
    # the credit was alive all along — its block seals now
    with Session(engine) as session:
        row = session.exec(select(Transaction).where(Transaction.chain_id == TARGET, Transaction.tx_hash == tx_hash)).first()
        row.status = "confirmed"
        row.block_height = 101
        session.add(row)
        session.commit()
    bridge._finalize_confirmed_transfers(TARGET)
    assert _record(engine, transfer_id).status == "completed", (
        "a transfer that turns out to be in a block must be corrected on a later check — also from 'failed'"
    )


def test_p8_really_dead_release_stays_failed(bridge, proposer_account, engine, monkeypatch):
    """Control: never sealed, genuinely dead — failed is the honest terminal
    state and the correction sweep must not manufacture evidence."""
    transfer_id, tx_hash, _empty = _drive_to_confirmed(bridge, proposer_account, engine, monkeypatch, attempts=2)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_redrive_max_attempts", 2)
    _seed_target_block(engine, TARGET, 100)
    bridge._finalize_confirmed_transfers(TARGET)
    _seed_target_block(engine, TARGET, 101)
    bridge._finalize_confirmed_transfers(TARGET)
    assert _record(engine, transfer_id).status == "failed"
    for _ in range(3):
        bridge._finalize_confirmed_transfers(TARGET)
        assert _record(engine, transfer_id).status == "failed", "no sealed release exists — nothing may correct this row"
