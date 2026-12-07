"""#4430 pins — bridge release credit must be deterministic and deduped per transfer.

``confirm_transfer`` hashed the release credit with ``int(time.time())`` —
a retry after a failed commit or kill minted a SECOND credit under a new
hash that nothing deduped (mempool dedups by tx_hash; apply has no
transfer_id check for BRIDGE_RELEASE), and the credit was admitted
(balance/mempool) before the record commit.

Fixes pinned here:

- ``target_tx_hash`` is deterministic per (transfer_id, target_chain);
- a ``BRIDGE_RELEASE`` Transaction row naming the transfer_id (sealed or
  preregistered, any hash) makes confirm finalize bookkeeping only — the
  recipient is NOT credited again;
- a pending mempool BRIDGE_RELEASE for the transfer_id (foreign hash)
  likewise blocks a second admission on the block-scoped path;
- a release row for a DIFFERENT transfer_id does not block the credit.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlmodel import Session, select

from aitbc_chain.cross_chain.bridge import BridgeStatus, CrossChainBridge
from aitbc_chain.mempool import PendingTransaction
from aitbc_chain.models import Account, CrossChainTransfer, Transaction

from .test_bridge_suite import _make_valid_proof, _register_signer, _store_block_header

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0xlivesender"
RECIPIENT = "0xliverecipient"
AMOUNT = 5000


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


def _locked_transfer(bridge: CrossChainBridge, proposer_account, engine):
    """Run lock -> stored record -> valid proof, mirroring the suite lifecycle."""
    _register_signer(bridge, proposer_account)
    with Session(engine) as session:
        session.add(Account(chain_id=SOURCE, address=SENDER, balance=AMOUNT * 2, nonce=0))
        session.commit()
    _store_block_header(engine, chain_id=SOURCE, height=10, proposer=proposer_account.address.lower())
    transfer = bridge.initiate_transfer(
        source_chain=SOURCE, target_chain=TARGET, sender=SENDER, recipient=RECIPIENT, amount=AMOUNT
    )
    assert transfer.status == BridgeStatus.locked
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer.transfer_id)
        assert record is not None
        proof = _make_valid_proof(record, proposer_account.key.hex())
    return transfer.transfer_id, proof


def _seed_release_row(
    engine,
    transfer_id: str,
    tx_hash: str = "0x" + "ee" * 32,
    block_height: int | None = 11,
    status: str = "confirmed",
    value: int = 0,
) -> None:
    """A BRIDGE_RELEASE Transaction row naming ``transfer_id`` — the artifact
    a committed (or sealed) previous attempt leaves behind. ``value`` defaults
    to the legacy anchor shape (0: the credit already moved at confirm);
    block-scoped credits persist ``value=release_amount`` at apply."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=TARGET,
                tx_hash=tx_hash,
                sender="bridge_release",
                recipient=RECIPIENT,
                payload={"type": "BRIDGE_RELEASE", "transfer_id": transfer_id, "amount": AMOUNT},
                value=value,
                fee=0,
                nonce=0,
                timestamp=datetime.now(UTC).isoformat(),
                block_height=block_height,
                status=status,
                type="BRIDGE_RELEASE",
            )
        )
        session.commit()


def _recipient_balance(engine) -> int:
    with Session(engine) as session:
        account = session.get(Account, (TARGET, RECIPIENT))
        return account.balance if account else 0


def _release_rows(engine, transfer_id: str) -> list[Transaction]:
    tid_col = Transaction.payload["transfer_id"].as_string()
    with Session(engine) as session:
        return list(
            session.exec(
                select(Transaction).where(
                    Transaction.chain_id == TARGET,
                    Transaction.type == "BRIDGE_RELEASE",
                    tid_col == transfer_id,
                )
            ).all()
        )


def test_release_tx_hash_is_deterministic_per_transfer(bridge, proposer_account, engine) -> None:
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    expected = hashlib.sha256(f"{transfer_id}:{TARGET}".encode()).hexdigest()
    assert confirmed.target_tx_hash == expected
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None and record.target_tx_hash == expected


def test_confirm_skips_credit_when_release_row_exists(bridge, proposer_account, engine) -> None:
    """A previous attempt's release row (any hash, sealed or preregistered)
    means the credit was already admitted — confirm must finalize the
    record WITHOUT crediting the recipient a second time."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    _seed_release_row(engine, transfer_id)
    # The already-applied credit: recipient holds exactly one release.
    with Session(engine) as session:
        session.add(Account(chain_id=TARGET, address=RECIPIENT, balance=AMOUNT, nonce=1))
        session.commit()

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    assert confirmed.status == BridgeStatus.confirmed
    assert _recipient_balance(engine) == AMOUNT  # not AMOUNT * 2
    rows = _release_rows(engine, transfer_id)
    assert len(rows) == 1  # the seeded row only — no second credit row


def test_confirm_credits_when_release_row_is_for_another_transfer(bridge, proposer_account, engine) -> None:
    """Negative control: a BRIDGE_RELEASE naming a DIFFERENT transfer_id
    must not block this transfer's credit."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    _seed_release_row(engine, "0xother-transfer")

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    assert confirmed.status == BridgeStatus.confirmed
    assert _recipient_balance(engine) == AMOUNT
    assert len(_release_rows(engine, transfer_id)) == 1


def test_confirm_skips_mempool_credit_when_pending_release_exists(bridge, proposer_account, engine, monkeypatch) -> None:
    """Block-scoped path: a pending mempool BRIDGE_RELEASE for this
    transfer_id — even under a foreign (pre-#4430 time-based) hash — must
    stop a second admission."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)

    class _FakeMempool:
        def __init__(self) -> None:
            self.entries = [
                PendingTransaction(
                    tx_hash="0x" + "ff" * 32,
                    content={
                        "from": "bridge_release",
                        "to": RECIPIENT,
                        "type": "BRIDGE_RELEASE",
                        "payload": {"type": "BRIDGE_RELEASE", "transfer_id": transfer_id, "amount": AMOUNT},
                    },
                    received_at=0.0,
                    fee=0,
                    size_bytes=1,
                )
            ]
            self.added: list = []

        def list_transactions(self, chain_id=None, *, limit=None):
            return self.entries

        def add(self, tx, chain_id=None, tx_hash=None):
            self.added.append(tx_hash)
            return tx_hash

    fake = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: fake)

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    assert confirmed.status == BridgeStatus.confirmed
    assert fake.added == []  # no second credit admitted
    assert _recipient_balance(engine) == 0  # block-scoped: credit lands at seal, not here


def test_confirm_redrives_when_release_row_was_rejected(bridge, proposer_account, engine, monkeypatch) -> None:
    """c118693 point 1: a ``status='rejected'`` release row is a DEAD credit —
    the apply path refused it. The dedup must not count it, or the retry
    finalizes a record whose recipient is never paid. The resubmit reuses
    the same deterministic hash, which ``_persist_rejected_txs`` flips back
    to ``confirmed`` when it seals."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    _seed_release_row(engine, transfer_id, tx_hash="0x" + "dd" * 32, block_height=None, status="rejected")

    class _FakeMempool:
        def __init__(self) -> None:
            self.added: list = []

        def list_transactions(self, chain_id=None, *, limit=None):
            return []

        def add(self, tx, chain_id=None, tx_hash=None):
            self.added.append(tx_hash)
            return tx_hash

    fake = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: fake)

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    assert confirmed.status == BridgeStatus.confirmed
    expected = hashlib.sha256(f"{transfer_id}:{TARGET}".encode()).hexdigest()
    assert fake.added == [expected]  # credit resubmitted under the same hash
    assert confirmed.target_tx_hash == expected
    # block-scoped path writes no Transaction row — the credit lives in the
    # mempool until apply; the rejected row stays as history.
    assert len(_release_rows(engine, transfer_id)) == 1


def test_confirm_stores_admitted_rows_hash_not_deterministic(bridge, proposer_account, engine) -> None:
    """c118693 point 2: a credit admitted under a pre-#4430 time-based (or
    foreign-relayer) hash must stamp THAT hash on the record — stamping the
    fresh deterministic hash leaves ``target_tx_hash`` pointing at a row
    that never seals, so the finalizer never completes the transfer."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    foreign_hash = "0x" + "ee" * 32
    _seed_release_row(engine, transfer_id, tx_hash=foreign_hash, block_height=11)
    with Session(engine) as session:
        session.add(Account(chain_id=TARGET, address=RECIPIENT, balance=AMOUNT, nonce=1))
        session.commit()

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    deterministic = hashlib.sha256(f"{transfer_id}:{TARGET}".encode()).hexdigest()
    assert deterministic != foreign_hash
    assert confirmed.target_tx_hash == foreign_hash
    with Session(engine) as session:
        record = session.get(CrossChainTransfer, transfer_id)
        assert record is not None and record.target_tx_hash == foreign_hash


def test_confirm_stores_mempool_admitted_hash(bridge, proposer_account, engine, monkeypatch) -> None:
    """Same as above for the block-scoped path: a pending mempool credit
    under a foreign hash wins ``target_tx_hash``."""
    transfer_id, proof = _locked_transfer(bridge, proposer_account, engine)
    foreign_hash = "0x" + "ab" * 32

    class _FakeMempool:
        def __init__(self) -> None:
            self.entries = [
                PendingTransaction(
                    tx_hash=foreign_hash,
                    content={
                        "from": "bridge_release",
                        "to": RECIPIENT,
                        "type": "BRIDGE_RELEASE",
                        "payload": {"type": "BRIDGE_RELEASE", "transfer_id": transfer_id, "amount": AMOUNT},
                    },
                    received_at=0.0,
                    fee=0,
                    size_bytes=1,
                )
            ]
            self.added: list = []

        def list_transactions(self, chain_id=None, *, limit=None):
            return self.entries

        def add(self, tx, chain_id=None, tx_hash=None):
            self.added.append(tx_hash)
            return tx_hash

    fake = _FakeMempool()
    monkeypatch.setattr("aitbc_chain.config.settings.block_scoped_preregistered_transactions", True)
    monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: fake)

    with patch("aitbc_chain.config.settings.bridge_block_signature_required", False):
        confirmed = bridge.confirm_transfer(transfer_id, proof)

    assert confirmed.status == BridgeStatus.confirmed
    assert fake.added == []
    assert confirmed.target_tx_hash == foreign_hash
