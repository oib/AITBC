"""BRIDGE-E2E-SCENARIO-1 (#4055) — the full lock→seal→proof→release path as one scenario.

The unit pins around the bridge (#4034 intake gate, #4037/#4038 proof
locators, #2252 nonce binding) each cover one hop; this file walks the whole
narrative on a real engine so a regression that only shows up when the hops
compose — a lock that signs but never seals, a proof that builds but releases
to the wrong chain, a refusal that still debits — fails here.

Legs (per the row):

1. signed lock → sealed signed block → proof issuance → release credit on the
   target chain;
2. missing lock-tx row → ``build_proof`` refuses, nothing is issued;
3. producer down / split mempool DB → ``initiate_transfer`` refuses at intake
   with **no account debit** — the split-DB case lands on the #4053
   process-local-store check (``sqlite:///:memory:`` can never be the shared
   producer store);
4. invalid/missing ``bridge_signature`` at ``block_version >= 9`` → apply
   rejection (with a valid-signature control).
"""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from eth_account import Account as EthAccount
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

_tests_dir = str(Path(__file__).resolve().parent)
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

# Apply-path helpers shared with the nonce-invariant suite (same convention as
# test_bridge_lock_signed_nonce_2252.py).
from test_tx_nonce_per_block_invariants import (  # noqa: E402
    ADDR_S,
    BALANCE0,
    CHAIN,
    FEE,
    NONCE0,
    _account_scalars,
    _apply,
    _bridge_lock_tx,
    fixture_db,  # noqa: F401
)

from aitbc.crypto.consensus_signing import sign_block_hash  # noqa: E402
from aitbc.crypto.crypto import generate_ethereum_private_key  # noqa: E402
from aitbc_chain.base_models import ChainParameter  # noqa: E402
from aitbc_chain.config import settings  # noqa: E402
from aitbc_chain.cross_chain.bridge import CrossChainBridge  # noqa: E402
from aitbc_chain.cross_chain.bridge_leaf import lock_leaf_value  # noqa: E402
from aitbc_chain.mempool import init_mempool  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.models import Account, Block, CrossChainTransfer, Transaction  # noqa: E402
from aitbc_chain.state.bridge_credit import sign_bridge_lock  # noqa: E402
from aitbc_chain.state.merkle_patricia_trie import MerklePatriciaTrie  # noqa: E402
from aitbc_chain.state.state_transition import StateTransition  # noqa: E402

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0x" + "11" * 20
RECIPIENT = "0x" + "22" * 20
HEIGHT = 7
LOCK_AMOUNT = 1_000
SENDER_BALANCE = 10_000_000
# The bridge authority key the intake signs locks with; its derived address is
# also the ChainParameter authority the v9+ apply gate verifies against.
BRIDGE_KEY = generate_ethereum_private_key()


@pytest.fixture()
def engine():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def bridge(engine):
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture()
def proposer() -> EthAccount:
    return EthAccount.create()


@pytest.fixture(autouse=True)
def _settings():
    """Legacy RPC-time mutation path, single-signer proofs, production flags
    pinned so host env cannot leak in."""
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
        patch("aitbc_chain.config.settings.bridge_release_enabled", False),
        patch("aitbc_chain.config.settings.bridge_multisig_enabled", False),
        patch("aitbc_chain.config.settings.bridge_block_signature_required", True),
        patch("aitbc_chain.config.settings.bridge_lock_leaf_v2_height", None),
        patch("aitbc_chain.config.settings.bridge_release_private_key", BRIDGE_KEY),
        patch("aitbc_chain.config.settings.enable_block_production", True),
        patch("aitbc_chain.config.settings.block_production_chains", ""),
    ):
        yield


@pytest.fixture(autouse=True)
def _restore_mempool():
    """init_mempool swaps the process singleton — restore it after each test."""
    import aitbc_chain.mempool as mempool_mod

    prior = mempool_mod._MEMPOOL
    try:
        yield
    finally:
        mempool_mod._MEMPOOL = prior


def _seed(engine, chain_id: str, address: str, balance: int) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=chain_id, address=address, balance=balance, nonce=0))
        session.commit()


def _account(engine, chain_id: str, address: str) -> Account | None:
    with Session(engine) as session:
        return session.get(Account, (chain_id, address))


def _initiate(bridge: CrossChainBridge) -> str:
    return bridge.initiate_transfer(SOURCE, TARGET, SENDER, RECIPIENT, LOCK_AMOUNT).transfer_id


def _seal(bridge: CrossChainBridge, engine: Any, proposer: EthAccount, transfer_ids: list[str]) -> Block:
    """Seal the given locks into one signed source block, as the proposer would."""
    with Session(engine) as session:
        trie = MerklePatriciaTrie()
        locks = []
        for tid in transfer_ids:
            record = session.get(CrossChainTransfer, tid)
            assert record is not None
            leaf = lock_leaf_value(record.transfer_id, record.amount, record.target_chain, record.recipient, HEIGHT)
            trie.put(tid.encode(), leaf.encode())
            lock_tx = session.exec(select(Transaction).where(Transaction.chain_id == SOURCE, Transaction.tx_hash == tid)).one()
            locks.append(lock_tx)
        bridge_state_root = "0x" + trie.get_root().hex()
        block = Block(
            chain_id=SOURCE,
            height=HEIGHT,
            hash="0x" + hashlib.sha256(f"{SOURCE}|{HEIGHT}|{bridge_state_root}".encode()).hexdigest(),
            parent_hash="0x" + "00" * 32,
            proposer=proposer.address.lower(),
            timestamp=datetime.now(UTC),
            tx_count=len(locks),
            state_root="0x" + "00" * 32,
            bridge_state_root=bridge_state_root,
            signature="",
            block_metadata=None,
        )
        block.signature = sign_block_hash(block, proposer.key.hex())
        for tx in locks:
            tx.block_height = HEIGHT
            session.add(tx)
        session.add(block)
        session.commit()
        session.refresh(block)
    bridge.store_block_header(
        {
            "chain_id": SOURCE,
            "height": block.height,
            "hash": block.hash,
            "parent_hash": block.parent_hash,
            "proposer": block.proposer,
            "state_root": block.state_root or "",
            "bridge_state_root": block.bridge_state_root or "",
            "signature": block.signature,
            "confirmation_count": 10,
            "finality_confirmed": True,
        }
    )
    return block


def _released_to(engine: Any, recipient: str) -> list[Transaction]:
    with Session(engine) as session:
        return list(
            session.exec(
                select(Transaction).where(
                    Transaction.chain_id == TARGET,
                    Transaction.type == "BRIDGE_RELEASE",
                    Transaction.recipient == recipient,
                )
            ).all()
        )


def _lock_signature(engine: Any, transfer_id: str) -> str | None:
    with Session(engine) as session:
        tx = session.exec(select(Transaction).where(Transaction.chain_id == SOURCE, Transaction.tx_hash == transfer_id)).one()
        return (tx.payload or {}).get("bridge_signature")


class TestFullPath:
    def test_signed_lock_seals_proves_and_releases(self, bridge, engine, proposer):
        """Leg 1+4 happy path: signed lock → sealed block → proof → target credit."""
        bridge.register_validator(SOURCE, proposer.address.lower(), "0x", 0)
        _seed(engine, SOURCE, SENDER, SENDER_BALANCE)

        transfer_id = _initiate(bridge)

        # Intake debited the sender and signed the lock with the bridge key.
        sender = _account(engine, SOURCE, SENDER)
        assert sender is not None and sender.balance < SENDER_BALANCE
        assert _lock_signature(engine, transfer_id) is not None

        _seal(bridge, engine, proposer, [transfer_id])
        proof = bridge.build_proof(transfer_id, source_chain=SOURCE)
        assert proof

        transfer = bridge.confirm_transfer(transfer_id, proof)
        assert transfer is not None

        # Release landed on the target chain: credit + release row + confirmed record.
        recipient = _account(engine, TARGET, RECIPIENT)
        assert recipient is not None and recipient.balance == LOCK_AMOUNT
        assert len(_released_to(engine, RECIPIENT)) == 1
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer_id)
            assert record is not None and record.status == "confirmed"


class TestMissingLockRow:
    def test_deleted_lock_tx_row_refuses_proof(self, bridge, engine, proposer):
        """Leg 2: the lock record exists but its Transaction row is gone —
        build_proof must refuse instead of anchoring a bogus proof."""
        bridge.register_validator(SOURCE, proposer.address.lower(), "0x", 0)
        _seed(engine, SOURCE, SENDER, SENDER_BALANCE)
        transfer_id = _initiate(bridge)
        _seal(bridge, engine, proposer, [transfer_id])

        with Session(engine) as session:
            tx = session.exec(
                select(Transaction).where(Transaction.chain_id == SOURCE, Transaction.tx_hash == transfer_id)
            ).one()
            session.delete(tx)
            session.commit()

        with pytest.raises(ValueError, match="not found in chain-a transaction store"):
            bridge.build_proof(transfer_id, source_chain=SOURCE)
        assert _released_to(engine, RECIPIENT) == []


class TestIntakeRefusal:
    def _refused_without_debit(self, bridge, engine):
        _seed(engine, SOURCE, SENDER, SENDER_BALANCE)
        mempool = __import__("aitbc_chain.mempool", fromlist=["get_mempool"]).get_mempool()
        before = mempool.size(SOURCE)

        with pytest.raises(ValueError, match="cannot reach a block producer"):
            _initiate(bridge)

        sender = _account(engine, SOURCE, SENDER)
        assert sender is not None and sender.balance == SENDER_BALANCE and sender.nonce == 0
        assert mempool.size(SOURCE) == before
        with Session(engine) as session:
            assert session.exec(select(CrossChainTransfer)).all() == []

    def test_producer_down_memory_mempool(self, bridge, engine, monkeypatch):
        """Leg 3a: in-memory mempool + production disabled → refused, no debit."""
        monkeypatch.setattr(settings, "enable_block_production", False)
        init_mempool(backend="memory")
        self._refused_without_debit(bridge, engine)

    def test_split_mempool_db_process_local_store(self, bridge, engine, monkeypatch):
        """Leg 3b: a DatabaseMempool on sqlite :memory: is per-process — the
        #4053 gate must not count it as reaching the producer."""
        monkeypatch.setattr(settings, "enable_block_production", False)
        init_mempool(backend="database", db_url="sqlite:///:memory:")
        self._refused_without_debit(bridge, engine)


class TestV9SignatureGate:
    def _authority(self, session: Session) -> None:
        # derive_ethereum_address(KEY_S) == ADDR_S — the fixture account's key.
        session.add(ChainParameter(chain_id=CHAIN, parameter="bridge_release_authority", value=ADDR_S, applied_height=None))
        session.flush()

    def test_missing_and_forged_signature_rejected_valid_accepted(self, fixture_db):  # noqa: F811
        """Leg 4: at block_version >= 9 an unsigned or wrongly-signed
        BRIDGE_LOCK fails apply; the correctly-signed control still applies."""
        engine, _factory = fixture_db
        st = StateTransition()

        with Session(engine) as session:
            self._authority(session)

            unsigned = _bridge_lock_tx(transfer_id="e2e-unsigned", amount=100, label="e2e-unsigned", nonce=NONCE0)
            unsigned.pop("bridge_signature")
            ok, err = _apply(st, session, unsigned, version=9)
            assert not ok and "bridge_signature" in err

            forged = _bridge_lock_tx(transfer_id="e2e-forged", amount=100, label="e2e-forged", nonce=NONCE0 + 1)
            forged["bridge_signature"] = sign_bridge_lock(forged, forged["tx_hash"], generate_ethereum_private_key())
            ok, err = _apply(st, session, forged, version=9)
            assert not ok and "bridge_signature" in err

            session.flush()
            # Both rejections mutated nothing.
            assert _account_scalars(session) == (NONCE0, BALANCE0)

            good = _bridge_lock_tx(transfer_id="e2e-valid", amount=100, label="e2e-valid", nonce=NONCE0 + 2)
            ok, err = _apply(st, session, good, version=9)
            assert ok, err
            session.flush()
            nonce, balance = _account_scalars(session)
            assert nonce == NONCE0 + 1 and balance == BALANCE0 - 100 - FEE
            session.commit()
