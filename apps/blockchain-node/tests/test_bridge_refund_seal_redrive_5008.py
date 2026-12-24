"""#5008 pins — a rejected or lost bridge refund must not strand the lock.

AUDIT-BR-REFUND-REJECTED-STRANDS-1: ``refund_transfer`` marked the row
``refunded`` as soon as the mempool accepted the BRIDGE_REFUND credit. A
refund rejected at apply (or lost before sealing) then left the row
``refunded`` forever — nothing resubmitted, a retry was refused, and the
sender's funds stayed locked. Hosts without a signing key (node0/node2's
rpc processes) emitted refunds that v5+ consensus can never seal, so every
refund issued there stranded this way.

Fixes pinned here:

- a keyless host refuses the refund before anything mutates — the row
  keeps its prior status (block-scoped path);
- the row waits in ``refunding`` until the refund SEALS — the finalizer
  flips it to ``refunded`` only on sealed evidence;
- a rejected/lost refund is re-driven under the same deterministic hash,
  capped and spaced; exhaustion reopens the row to ``pending`` (terminal
  would brick the sender's locked funds);
- a credit alive in the mempool is not re-driven; a second refund invocation
  is refused while the row is ``refunding``;
- the seal-flip writes ``refunded`` to the shared ledger — the terminal write
  the claim mutex enforces lane-consistency on (the auditor's addition on top
  of the claim-mutex world, closing the lapse window #5059 exploits);
- the refund claim is renewed while the leg is in flight and before every
  re-emission — a conflict (the release lane fairly claimed after a lapse)
  stops the re-drive rather than double-paying.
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
    """A host that can sign bridge credits."""
    from eth_account import Account as EthAccount

    key = EthAccount.create().key.hex()
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", key)
    return key


@pytest.fixture
def keyless(monkeypatch):
    """A host with no signing key anywhere (settings or env)."""
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", "")
    for name in ("BRIDGE_RELEASE_PRIVATE_KEY", "BRIDGE_RELEASE_KEYS_JSON", "ESCROW_RELEASE_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)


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


def _refund_hash(transfer_id: str = TID) -> str:
    return hashlib.sha256(f"{transfer_id}:refund:{SOURCE}".encode()).hexdigest()


def _seed(engine, *, status: str = "pending") -> None:
    """Refundable transfer row plus its sealed BRIDGE_LOCK."""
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


def _write_refund_tx(engine, *, block_height, status: str) -> None:
    """Persist the refund tx as consensus would: rejected rows carry no
    block height; sealed rows do."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=_refund_hash(),
                type="BRIDGE_REFUND",
                status=status,
                sender="bridge_refund",
                recipient=SENDER,
                value=AMOUNT,
                fee=0,
                nonce=0,
                payload={"transfer_id": TID, "lock_tx_hash": TID},
                envelope={},
                block_height=block_height,
            )
        )
        session.commit()


def _seed_chain_block(engine, height: int) -> None:
    """Advance the chain head — the #5229 death proof reads sealed blocks."""
    from aitbc_chain.base_models import Block

    with Session(engine) as session:
        session.add(
            Block(
                chain_id=SOURCE,
                height=height,
                hash="0x" + f"{height:064x}",
                parent_hash="0x" + "00" * 32,
                proposer="0xproposer",
            )
        )
        session.commit()


def _age_last_attempt(engine, seconds: int = 3600) -> None:
    """Age the refund attempt stamp so the redrive spacing gate passes."""
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, TID)
        record.refund_last_attempt_at = datetime.now(UTC) - timedelta(seconds=seconds)
        session.add(record)
        session.commit()


# ---------------------------------------------------------------------------
# Keyless refusal
# ---------------------------------------------------------------------------


def test_keyless_host_refuses_and_row_unchanged(bridge, engine, monkeypatch, keyless):
    _seed(engine)
    mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: mempool)
    # #5008 ordering: the refusal lands before the ledger claim too — a
    # refused refund must never hold the mutex it could never fulfil.
    ledger_writes, ledger_claims = _ledger_wire(monkeypatch)

    with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
        with pytest.raises(ValueError, match="signing key"):
            bridge.refund_transfer(TID, SENDER)

    assert _get(engine).status == "pending"
    assert mempool.added == []
    assert ledger_claims == [], "a keyless-refused refund must not take the ledger claim"
    assert ledger_writes == []


# ---------------------------------------------------------------------------
# refunding lifecycle
# ---------------------------------------------------------------------------


def test_refund_marks_refunding_not_refunded(bridge, engine, monkeypatch, keyed):
    _seed(engine)
    mempool = _FakeMempool()
    _refund(bridge, monkeypatch, mempool)

    assert _get(engine).status == "refunding"
    assert mempool.added == [_refund_hash()]


def test_second_refund_refused_while_refunding(bridge, engine, monkeypatch, keyed):
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())

    with patch.object(CrossChainBridge, "_chain_db_ready", return_value=False):
        with pytest.raises(ValueError, match="cannot be refunded in status 'refunding'"):
            bridge.refund_transfer(TID, SENDER)


def test_sealed_refund_flips_to_refunded(bridge, engine, monkeypatch, keyed):
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_refund_tx(engine, block_height=7, status="confirmed")

    assert bridge._finalize_refunding_transfers(SOURCE) == 1
    assert _get(engine).status == "refunded"


def test_unsealed_refund_stays_refunding(bridge, engine, monkeypatch, keyed):
    """The normal pre-seal window: credit alive in the mempool, no chain row
    yet — no flip, no re-drive."""
    from aitbc_chain.mempool import PendingTransaction

    _seed(engine)
    live = _FakeMempool(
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
    _refund(bridge, monkeypatch, live)
    live.added.clear()

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert live.added == []
    record = _get(engine)
    assert record.status == "refunding"
    assert record.refund_attempts == 0


# ---------------------------------------------------------------------------
# Re-drive
# ---------------------------------------------------------------------------


def test_rejected_refund_is_redriven_under_same_hash(bridge, engine, monkeypatch, keyed):
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    # The apply path refused the drained credit.
    _write_refund_tx(engine, block_height=None, status="rejected")

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    # #5229: death is mempool absence proven across a sealed block — the
    # first absent pass only stamps the height.
    _seed_chain_block(engine, 100)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [], "first absence is never death — the drain window must survive it"
    _seed_chain_block(engine, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [_refund_hash()]
    record = _get(engine)
    assert record.status == "refunding"
    assert record.refund_attempts == 1
    assert record.refund_last_attempt_at is not None

    # The spacing pin, isolated: death proven afresh but the interval
    # unelapsed — no resubmit.
    redrive_mempool.added.clear()
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [], "the proof restarts after a re-drive — this pass only re-stamps"
    _seed_chain_block(engine, 102)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [], "proven death inside the interval must not resubmit"
    assert _get(engine).refund_attempts == 1


def test_redrive_after_interval(bridge, engine, monkeypatch, keyed):
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_refund_tx(engine, block_height=None, status="rejected")
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_refund_redrive_interval_seconds", 0)

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    # With the interval at zero every proven death re-drives — and each
    # proof needs its own sealed-block advance (#5229).
    _seed_chain_block(engine, 100)
    bridge._finalize_refunding_transfers(SOURCE)  # stamps 100
    _seed_chain_block(engine, 101)
    bridge._finalize_refunding_transfers(SOURCE)  # proven — redrive 1
    assert redrive_mempool.added == [_refund_hash()]
    _seed_chain_block(engine, 102)
    bridge._finalize_refunding_transfers(SOURCE)  # re-stamps at 102 after the re-drive cleared the proof
    assert redrive_mempool.added == [_refund_hash()], "a re-stamped absence is not yet death"
    _seed_chain_block(engine, 103)
    bridge._finalize_refunding_transfers(SOURCE)  # proven again — redrive 2
    assert redrive_mempool.added == [_refund_hash(), _refund_hash()]
    assert _get(engine).refund_attempts == 2


def test_exhaustion_reopens_to_pending(bridge, engine, monkeypatch, keyed, caplog):
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_refund_tx(engine, block_height=None, status="rejected")
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_refund_redrive_max_attempts", 2)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_refund_redrive_interval_seconds", 0)
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, TID)
        record.refund_attempts = 2
        record.refund_last_attempt_at = datetime.now(UTC)
        session.add(record)
        session.commit()

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    # #5229: reopening needs proven death — absence across a sealed block.
    _seed_chain_block(engine, 100)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert _get(engine).status == "refunding", "first absence is never death — the drain window must survive it"
    _seed_chain_block(engine, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == []
    assert _get(engine).status == "pending"
    value = None
    for line in metrics_registry.render_prometheus().splitlines():
        if line.startswith("bridge_finalizer_refund_redrive_exhausted_total "):
            value = float(line.rsplit(" ", 1)[1])
    assert value == 1.0
    assert any("reopened to pending" in r.getMessage() for r in caplog.records)


def test_keyless_redrive_is_skipped(bridge, engine, monkeypatch, keyed):
    """A re-drive on a host whose key vanished must not emit an unsigned
    credit — the row waits in refunding for a keyed pass."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _write_refund_tx(engine, block_height=None, status="rejected")
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_refund_redrive_interval_seconds", 0)
    monkeypatch.setattr("aitbc_chain.config.settings.bridge_release_private_key", "")
    for name in ("BRIDGE_RELEASE_PRIVATE_KEY", "BRIDGE_RELEASE_KEYS_JSON", "ESCROW_RELEASE_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == []
    assert _get(engine).status == "refunding"


# ---------------------------------------------------------------------------
# Shared-ledger integration (the auditor's claim-mutex additions)
# ---------------------------------------------------------------------------


def _ledger_wire(monkeypatch, *, claim_verdicts=None):
    """Wire the shared-ledger client as enabled, capturing its calls.

    Returns (write_status_calls, claim_calls). ``claim_verdicts`` is a list
    of verdicts popped in order — default ``("claimed", {})`` for every call.
    """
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


def test_seal_flip_writes_refunded_to_shared_ledger(bridge, engine, monkeypatch, keyed):
    """The auditor's first addition: the terminal writeback at the seal-flip.
    Once 'refunded' lands on the shared ledger the release lane can never
    claim again — the lapse window closes at the source."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    writes, _claims = _ledger_wire(monkeypatch)
    _write_refund_tx(engine, block_height=7, status="confirmed")

    assert bridge._finalize_refunding_transfers(SOURCE) == 1
    assert _get(engine).status == "refunded"
    assert (TID, "refunded", _refund_hash()) in writes


def test_redrive_renews_claim_before_reemit(bridge, engine, monkeypatch, keyed):
    """The auditor's second addition: the re-drive renews the refund claim —
    the lease cannot lapse while the credit is still being re-driven."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _writes, claims = _ledger_wire(monkeypatch)
    _write_refund_tx(engine, block_height=None, status="rejected")

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)
    _seed_chain_block(engine, 100)
    bridge._finalize_refunding_transfers(SOURCE)  # stamps the absence
    _seed_chain_block(engine, 101)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [_refund_hash()]
    refund_claims = [c for c in claims if c[1] == "refund"]
    assert refund_claims, "the re-drive must renew the refund claim before re-emitting"
    assert all(c[2] == _refund_hash() for c in refund_claims)


def test_redrive_stopped_by_conflicting_claim(bridge, engine, monkeypatch, keyed):
    """A conflict at renewal means the release lane fairly claimed after a
    lapse — re-emitting the credit would be the exact double-pay the mutex
    exists to prevent. The pass skips instead."""
    _seed(engine)
    _refund(bridge, monkeypatch, _FakeMempool())
    _writes, claims = _ledger_wire(monkeypatch, claim_verdicts=[("conflict", {"claim_kind": "release"})])
    _write_refund_tx(engine, block_height=None, status="rejected")

    redrive_mempool = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: redrive_mempool)
    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert redrive_mempool.added == [], "a conflicting claim must stop the re-emission"
    record = _get(engine)
    assert record.status == "refunding"
    assert record.refund_attempts == 0, "a skipped pass must not consume an attempt"


def test_alive_credit_renews_claim(bridge, engine, monkeypatch, keyed):
    """While the credit sits alive in the mempool the lease is renewed — a
    lapse mid-flight is exactly the window the release lane could slip a
    claim into."""
    from aitbc_chain.mempool import PendingTransaction

    _seed(engine)
    live = _FakeMempool(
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
    _refund(bridge, monkeypatch, live)
    live.added.clear()
    _writes, claims = _ledger_wire(monkeypatch)

    assert bridge._finalize_refunding_transfers(SOURCE) == 0
    assert live.added == [], "a live credit is never re-driven"
    refund_claims = [c for c in claims if c[1] == "refund"]
    assert refund_claims, "an alive-in-mempool credit must renew the refund claim"
    assert _get(engine).status == "refunding"
