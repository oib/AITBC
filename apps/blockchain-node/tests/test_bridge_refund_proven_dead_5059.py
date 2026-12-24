"""#5059 pins — "proven dead" means no credit queued or sealed, not a stale row.

AUDIT-BR-REFUND-CLAIM-LAPSE-1 (phase-4 input, 23 Dec): the refund re-drive
resubmits the credit under the SAME deterministic hash, so a re-queued
credit is alive in the mempool independently of what the old transaction
row says. But ``_maybe_redrive_rejected_refund`` reads liveness from the
row: a row in state ``rejected`` counts as dead even while the same credit
is queued and can still seal. At max attempts the row reopens to
``pending`` immediately — the claim stops being renewed, the lease lapses,
and the release lane can claim a transfer whose refund credit is still
alive: the double-pay the mutex exists to prevent.

The auditor's matrix, reproduced byte-for-byte:

| old row ``rejected``, credit alive in the mempool | next pass | after the credit seals |
|---|---|---|
| 5 attempts | must stay ``refunding`` | ``refunded`` |
| 4 attempts (control) | ``refunding`` | ``refunded`` |
| genuine death (mempool empty) | reopens/redrives as before | — |
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import Account, CrossChainTransfer, Transaction

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0xrefundsender"
RECIPIENT = "0xrecipient"
AMOUNT = 3000
TID = "0x" + "ab" * 16

OLD = datetime.now(UTC) - timedelta(days=2)


@pytest.fixture(autouse=True)
def _chains():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.chain_id", SOURCE),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True),
    ):
        yield


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics_registry.reset()
    yield
    metrics_registry.reset()


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(eng)
    yield eng
    chain_metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def bridge(engine):
    return CrossChainBridge(lambda chain_id="": Session(engine))


@pytest.fixture
def keyed(monkeypatch):
    from eth_account import Account as EthAccount

    key = EthAccount.create().key.hex()
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", key)
    return key


class _FakeMempool:
    def __init__(self, entries: list | None = None) -> None:
        self.entries = list(entries or [])
        self.added: list = []

    def list_transactions(self, chain_id=None, *, limit=None):
        return self.entries

    def add(self, tx, chain_id=None, tx_hash=None):
        self.added.append(tx_hash)
        return tx_hash


def _refund_hash(transfer_id: str = TID) -> str:
    return hashlib.sha256(f"{transfer_id}:refund:{SOURCE}".encode()).hexdigest()


def _live_mempool() -> _FakeMempool:
    """A mempool carrying the re-queued refund credit — the same deterministic
    hash the re-drive resubmits, alive independently of the old row."""
    from aitbc_chain.mempool import PendingTransaction

    return _FakeMempool(
        entries=[
            PendingTransaction(
                tx_hash=_refund_hash(),
                content={"type": "BRIDGE_REFUND", "payload": {"transfer_id": TID}},
                received_at=0.0,
                fee=0,
                size_bytes=1,
            )
        ]
    )


def _ledger_wire(monkeypatch, *, claim_verdicts=None):
    writes: list[tuple] = []
    claims: list[tuple] = []
    verdicts = list(claim_verdicts or [])

    def fake_write_status(transfer_id, status, *, target_tx_hash=None, proof_hash=None, confirm_time=None):
        writes.append((transfer_id, status, target_tx_hash))
        return True

    def fake_claim_transfer(transfer_id, kind, *, tx_hash=None, lease_seconds=600):
        claims.append((transfer_id, kind, tx_hash))
        if verdicts:
            return verdicts.pop(0)
        return "claimed", {"transfer_id": transfer_id}

    monkeypatch.setattr("aitbc_chain.cross_chain.bridge_ledger.ledger_enabled", lambda: True)
    monkeypatch.setattr("aitbc_chain.cross_chain.bridge_ledger.write_status", fake_write_status)
    monkeypatch.setattr("aitbc_chain.cross_chain.bridge_ledger.claim_transfer", fake_claim_transfer)
    return writes, claims


def _seed(engine, *, status: str = "pending") -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 4, nonce=0))
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=TID,
                type="BRIDGE_LOCK",
                status="sealed",
                sender=SENDER,
                recipient=RECIPIENT,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID},
                envelope={},
                block_height=1,
            )
        )
        session.add(
            CrossChainTransfer(
                transfer_id=TID,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=AMOUNT,
                asset="native",
                status=status,
                source_tx_hash=TID,
                lock_time=OLD,
            )
        )
        session.commit()


def _get(engine, tid: str = TID) -> CrossChainTransfer:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, tid)
        assert record is not None
        return record


def _refund(bridge, monkeypatch, mempool) -> None:
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: mempool)
    with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
        bridge.refund_transfer(TID, SENDER)


def _write_rejected_refund_row(engine) -> None:
    """The old transaction row as consensus persist it: rejected at apply,
    no block height — the requeued credit has not sealed yet."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=_refund_hash(),
                type="BRIDGE_REFUND",
                status="rejected",
                sender="bridge_refund",
                recipient=SENDER,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID, "lock_tx_hash": TID},
                envelope={},
                block_height=None,
            )
        )
        session.commit()


def _seal_refund_row(engine) -> None:
    """The requeued credit seals: consensus flips the SAME row (same hash)
    to confirmed with a block height."""
    with Session(engine) as session:
        row = session.exec(
            # same deterministic hash — the requeued credit IS this row's tx
            __import__("sqlmodel").select(Transaction).where(Transaction.tx_hash == _refund_hash())
        ).first()
        assert row is not None
        row.status = "confirmed"
        row.block_height = 7
        session.add(row)
        session.commit()


def _set_attempts(engine, attempts: int) -> None:
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, TID)
        record.refund_attempts = attempts
        record.refund_last_attempt_at = datetime.now(UTC)
        session.add(record)
        session.commit()


def _seed_chain_block_local(engine, chain_id: str, height: int) -> None:
    """Local copy of the #4443 height driver — the sibling uses package-mode
    relative imports and cannot be bare-imported from this harness."""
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


# ---------------------------------------------------------------------------
# The auditor's attack rows — a live credit must never count as dead
# ---------------------------------------------------------------------------


def test_live_credit_at_max_attempts_stays_refunding(bridge, engine, monkeypatch, keyed):
    """The audit's 5-attempt row: old row rejected, credit alive in the
    mempool — the pass must NOT reopen to pending. Pre-fix the row reopens,
    the claim lapses at most one lease later, and the release lane can slip
    in while the refund credit is still sealable — the double-pay."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    _set_attempts(engine, 5)
    live = _live_mempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding", (
        "a credit queued in the mempool is not dead — reopening while it can still seal is the audit's hole"
    )
    assert live.added == [], "a live credit is never re-driven"


def test_live_credit_at_max_attempts_renews_the_claim(bridge, engine, monkeypatch, keyed):
    """The renewal half of the same row: while the credit is alive the lease
    must not run out — the auditor measured 0 renewals at 5 attempts."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _writes, claims = _ledger_wire(monkeypatch)
    _write_rejected_refund_row(engine)
    _set_attempts(engine, 5)
    live = _live_mempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    refund_claims = [c for c in claims if c[1] == "refund"]
    assert refund_claims, "an alive credit at max attempts must still renew the refund claim"


def test_live_credit_then_seals_flips_refunded(bridge, engine, monkeypatch, keyed):
    """The audit's full column: pass with the credit alive (stays refunding),
    then the credit seals — the row must reach refunded. Pre-fix the reopen
    to pending takes the row out of the finalizer's scan forever: it 'stays
    pending for the refund pass' even though the sender was repaid."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    _set_attempts(engine, 5)
    live = _live_mempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding"

    _seal_refund_row(engine)
    assert bridge._finalize_refunding_transfers(SOURCE) == 1
    assert _get(engine).status == "refunded"


def test_control_four_attempts_live_credit_stays_refunding(bridge, engine, monkeypatch, keyed):
    """CONTROL — the audit's 4-attempt row: already correct pre-fix because
    the interval gate fires before exhaustion; pinned so the fix cannot
    regress it."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    _set_attempts(engine, 4)
    live = _live_mempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: live)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding"


# ---------------------------------------------------------------------------
# Controls — genuine death behaviour is unchanged
# ---------------------------------------------------------------------------


def test_genuine_death_at_max_attempts_still_reopens(bridge, engine, monkeypatch, keyed):
    """CONTROL — when NO credit is queued or sealed (mempool empty, row
    rejected), exhaustion still reopens to pending. Since #5229 death is
    proven, not first-absence: the harness drives the two-beat shape —
    absence stamped at one height, proven once the head advances past it."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    _set_attempts(engine, 5)
    empty = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)

    _seed_chain_block_local(engine, SOURCE, 100)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding", "first absence is never death (#5229)"
    _seed_chain_block_local(engine, SOURCE, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "pending"
    assert empty.added == []


def test_genuine_death_mid_attempts_still_redrives(bridge, engine, monkeypatch, keyed):
    """CONTROL — a genuinely dead credit (no row or rejected, nothing in the
    mempool) is still re-driven under the same deterministic hash."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_rejected_refund_row(engine)
    empty = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: empty)

    _seed_chain_block_local(engine, SOURCE, 100)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert empty.added == [], "first absence is never death (#5229) — nothing re-driven yet"
    _seed_chain_block_local(engine, SOURCE, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert empty.added == [_refund_hash()]
    assert _get(engine).refund_attempts == 1
    assert _get(engine).status == "refunding"
