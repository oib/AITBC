"""#4038: ``build_proof`` must refuse when the lock tx row is absent.

A ``CrossChainTransfer`` record whose lock ``Transaction`` row is missing
from this node's store (a node-local intake record the relayer cannot
see, or a lock that was never indexed) used to fall through to the
caller's default ``block_height=1`` and silently anchor genesis — the
relayer then emitted an ``merkle_proof=[]`` rejection every pass. The
proof builder now refuses up front, and the RPC route's all-zero
``block_hash`` sentinel is normalized to unset so it cannot bypass the
unsealed-lock guard or short-circuit the tx-row/CCT-hint locators.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import CrossChainTransfer, Transaction

SOURCE = "chain-a"
TARGET = "chain-b"
SENDER = "0x" + "11" * 20
RECIPIENT = "0x" + "22" * 20
ZERO_HASH = "0x" + "00" * 32


@pytest.fixture
def engine():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    chain_metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def bridge(engine) -> CrossChainBridge:
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture(autouse=True)
def _settings():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
        patch("aitbc_chain.config.settings.bridge_release_enabled", False),
        patch("aitbc_chain.config.settings.bridge_lock_leaf_v2_height", None),
    ):
        yield


def _seed_transfer(engine, transfer_id: str = "0x" + "55" * 32) -> None:
    with Session(engine) as session:
        session.add(
            CrossChainTransfer(
                transfer_id=transfer_id,
                source_chain=SOURCE,
                target_chain=TARGET,
                sender=SENDER,
                recipient=RECIPIENT,
                amount=1_000,
                asset="native",
                status="pending",
                source_tx_hash=transfer_id,
                lock_time=datetime.now(UTC),
            )
        )
        session.commit()


def _seed_lock_tx(engine, transfer_id: str, block_height: int | None) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=SOURCE,
                tx_hash=transfer_id,
                type="BRIDGE_LOCK",
                sender=SENDER,
                recipient="bridge_lock",
                nonce=0,
                value=1_000,
                fee=0,
                payload={},
                status="confirmed" if block_height else "pending",
                block_height=block_height,
            )
        )
        session.commit()


class TestMissingLockRow:
    def test_absent_lock_tx_refuses_instead_of_anchoring_genesis(self, bridge, engine):
        """The #4038 incident shape: record present, Transaction row absent.

        Before the fix this fell through to ``block_height=1`` and built a
        proof anchored at genesis with an empty merkle proof.
        """
        transfer_id = "0x" + "55" * 32
        _seed_transfer(engine, transfer_id)

        with pytest.raises(ValueError, match="not found in chain-a transaction store"):
            bridge.build_proof(transfer_id, source_chain=SOURCE)

    def test_absent_lock_tx_refuses_with_route_zero_hash(self, bridge, engine):
        """The /bridge/proof route passes block_hash='0x'+'00'*32 when unset —
        the sentinel must normalize to absent, not act as a locator."""
        transfer_id = "0x" + "55" * 32
        _seed_transfer(engine, transfer_id)

        with pytest.raises(ValueError, match="not found in chain-a transaction store"):
            bridge.build_proof(transfer_id, source_chain=SOURCE, block_hash=ZERO_HASH)


class TestUnsealedLockRow:
    def test_unsealed_lock_refuses_with_route_zero_hash(self, bridge, engine):
        """A pending (unsealed) lock row plus the route's zero-hash sentinel
        used to skip the ``not block_hash`` guard and anchor the default
        height; now it reports the real state."""
        transfer_id = "0x" + "55" * 32
        _seed_transfer(engine, transfer_id)
        _seed_lock_tx(engine, transfer_id, block_height=None)

        with pytest.raises(ValueError, match="is not sealed in a block yet"):
            bridge.build_proof(transfer_id, source_chain=SOURCE, block_hash=ZERO_HASH)

    def test_unsealed_lock_refuses_without_hash(self, bridge, engine):
        transfer_id = "0x" + "55" * 32
        _seed_transfer(engine, transfer_id)
        _seed_lock_tx(engine, transfer_id, block_height=None)

        with pytest.raises(ValueError, match="is not sealed in a block yet"):
            bridge.build_proof(transfer_id, source_chain=SOURCE)
