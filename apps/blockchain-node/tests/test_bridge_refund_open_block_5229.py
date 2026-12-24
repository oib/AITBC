"""#5229 pins — a bridge refund still waiting must never count as lost.

The refund-side mirror of #5239: pre-fix ``_maybe_redrive_rejected_refund``
read death from one pass's mempool absence — but the proposer drains the
pool while it builds a block, and inside that window a live refund credit
is invisible. At the attempt cap that misreading reopens the transfer to
``pending`` while the credit is about to seal: the claim stops renewing,
the lease lapses, and the release lane slips in — the double-pay #5059
exists to prevent, reintroduced through the drain window.

The primitive is the one #5239 settled for the release side, mirrored
verbatim so the file carries ONE death semantics:

- first absence is never death — the pass stamps the chain height;
- death is exactly 'still absent AND the head advanced past that height';
- a reappearing credit resets the proof;
- unreadable height / no blocks / a stalled chain all fail toward alive;
- proven death still re-drives below the cap and reopens at the cap.
"""

from __future__ import annotations

import pytest

from test_bridge_refund_proven_dead_5059 import (
    SOURCE,
    TID,
    _FakeMempool,
    _get,
    _ledger_wire,
    _live_mempool,
    _refund,
    _refund_hash,
    _seed,
    _set_attempts,
    _write_rejected_refund_row,
)


# Fixtures are module-scoped in pytest — the harness helpers cross-import fine
# but the fixtures themselves are copied from the 5059 sibling.


@pytest.fixture(autouse=True)
def _chains():
    from unittest.mock import patch as _p

    with (
        _p("aitbc_chain.config.settings.supported_chains", f"{SOURCE},chain-b"),
        _p("aitbc_chain.config.settings.chain_id", SOURCE),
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
    from sqlmodel import Session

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
    """The ledger wiring every pass of these shapes needs (#5006 claim path)."""
    _ledger_wire(monkeypatch)


def _seed_chain_block_local(engine, chain_id: str, height: int) -> None:
    """Local copy of the #4443 height driver — the sibling uses package-mode
    relative imports and cannot be bare-imported from this harness."""
    from aitbc_chain.base_models import Block
    from sqlmodel import Session as _S

    with _S(engine) as session:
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


def test_p1_audit_verbatim_exhausted_row_survives_the_open_block_window(bridge, engine, monkeypatch, keyed):
    """Done-when verbatim: all attempts used, the refund leaves the mempool
    for one block, the check runs — the transfer stays refunding."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    empty = _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    # the drain-window pass: the credit is invisible because the proposer
    # is building block 101 — first absence must not be death
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding", (
        "reopened to pending inside the drain window — the claim lapses and the release lane slips in: "
        "the exact double-pay the audit describes"
    )
    assert empty.added == [], "no re-drive on a first absence"


def test_p2_proven_death_still_reopens_at_the_cap(bridge, engine, monkeypatch, keyed):
    """The primitive still dies when it should: absent across a sealed
    block boundary at the cap reopens to pending exactly as before."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "refunding"
    _seed_chain_block_local(engine, SOURCE, 101)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "pending", "proven death must still reopen — the recovery is preserved"


def test_p3_reappearing_credit_resets_the_proof(bridge, engine, monkeypatch, keyed):
    """The abort+requeue shape: absent at 100 (proof stamped), the block
    aborts and the credit reappears (proof cleared) — a later absence must
    prove itself afresh, not complete the stale stamp."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    empty = _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)  # stamps 100
    # the block aborted — the credit is back in the pool
    live = _live_mempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)
    _seed_chain_block_local(engine, SOURCE, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding"
    # drained again for block 102 — a FRESH absence, stamped at 101:
    # a pass with the head AT 101 must not complete it
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding", "a stale stamp completing the fresh absence is the false death"
    _seed_chain_block_local(engine, SOURCE, 102)
    bridge._finalize_refunding_transfers(SOURCE)
    assert _get(engine).status == "pending", "and the fresh proof does complete across the boundary"


def test_p4_no_blocks_at_all_is_never_death(bridge, engine, monkeypatch, keyed):
    """Unreadable height fails toward alive — 'pending' is re-refundable
    territory, uncertainty may never produce it."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    empty = _empty_pass_setup(monkeypatch)
    for _ in range(3):
        assert bridge._finalize_refunding_transfers(SOURCE) == 0
        assert _get(engine).status == "refunding"
    assert empty.added == []


def test_p5_height_never_advancing_is_never_death(bridge, engine, monkeypatch, keyed):
    """A stalled chain can never produce a false death verdict — repeated
    passes at the same head keep the row refunding forever."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    _set_attempts(engine, 5)
    _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    for _ in range(3):
        assert bridge._finalize_refunding_transfers(SOURCE) == 0
        assert _get(engine).status == "refunding", "head never past the stamp — death unprovable by construction"


def test_p6_proven_death_below_cap_still_redrives(bridge, engine, monkeypatch, keyed):
    """Control: the #4443 recovery survives the primitive — proven death
    below the cap re-drives under the same deterministic hash."""
    _drive_to_refunding(bridge, engine, monkeypatch)
    empty = _empty_pass_setup(monkeypatch)
    _seed_chain_block_local(engine, SOURCE, 100)
    bridge._finalize_refunding_transfers(SOURCE)
    _seed_chain_block_local(engine, SOURCE, 101)
    # spacing: the initial refund is fresh — age the last-attempt stamp
    from datetime import UTC, datetime, timedelta

    from sqlmodel import Session

    from aitbc_chain.models import CrossChainTransfer

    with Session(engine) as session:
        record = session.get(CrossChainTransfer, TID)
        record.refund_last_attempt_at = datetime.now(UTC) - timedelta(seconds=3600)
        session.add(record)
        session.commit()
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert empty.added == [_refund_hash()], "proven death re-drives the same deterministic hash"
    assert _get(engine).status == "refunding"
