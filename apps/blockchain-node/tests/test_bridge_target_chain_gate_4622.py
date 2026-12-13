"""#4622 — ``initiate_transfer`` refuses lock targets outside ``bridge_supported_chains``.

``/bridge/lock`` reaches ``initiate_transfer`` without the target-chain gate
that ``_lock_transfer`` applies on ``/swap`` and ``/cross-chain/bridge``. A
lock to a nonexistent or unserved target was admitted: nothing seals a
``BRIDGE_LOCK`` for it, the ``CrossChainTransfer`` row stayed ``pending``
forever while the sender was debited, and unlock refused because the lock
never sealed. The chokepoint now refuses the target before any funds move.
"""

from __future__ import annotations


import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.base_models import CrossChainTransfer
from aitbc_chain.config import settings
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.mempool import get_mempool
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account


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


def _seed(engine, chain_id: str, address: str, balance: int) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=chain_id, address=address, balance=balance, nonce=0))
        session.commit()


def _account(engine, chain_id: str, address: str) -> Account:
    with Session(engine) as session:
        acc = session.get(Account, (chain_id, address))
        assert acc is not None
        session.expunge(acc)
        return acc


@pytest.fixture()
def production_env(monkeypatch):
    """Pin the production flags the intake gates read so host env cannot leak in."""
    monkeypatch.delenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.delenv("ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.setattr(settings, "enable_block_production", True)
    monkeypatch.setattr(settings, "block_production_chains", "")
    return monkeypatch


class TestInitiateTransferTargetChainGate:
    def test_refuses_unlisted_target_and_writes_nothing(self, bridge, engine, production_env, monkeypatch):
        monkeypatch.setattr(settings, "bridge_supported_chains", "aitbc-test-1")
        _seed(engine, "chain-a", "0xsender", 10_000)
        mempool = get_mempool()
        before = mempool.size("chain-a")

        with pytest.raises(ValueError, match="not in bridge_supported_chains"):
            bridge.initiate_transfer("chain-a", "nosuch-chain-xyz", "0xsender", "0xrecipient", 1000)

        # No debit, no transfer row, no mempool entry — nothing was registered.
        assert _account(engine, "chain-a", "0xsender").balance == 10_000
        assert _account(engine, "chain-a", "0xsender").nonce == 0
        assert mempool.size("chain-a") == before
        with Session(engine) as session:
            assert session.exec(select(CrossChainTransfer)).all() == []

    def test_refuses_island_sounding_target_not_on_bridge_list(self, bridge, engine, production_env, monkeypatch):
        # The sandbox repro: 'aitbc-test-1-island' is a plausible chain id but
        # not a chain the bridge serves.
        monkeypatch.setattr(settings, "bridge_supported_chains", "aitbc-test-1")
        _seed(engine, "aitbc-test-1", "0xsender", 10_000)

        with pytest.raises(ValueError, match="not in bridge_supported_chains"):
            bridge.initiate_transfer("aitbc-test-1", "aitbc-test-1-island", "0xsender", "0xrecipient", 1000)

    def test_allows_listed_target(self, bridge, engine, production_env, monkeypatch):
        monkeypatch.setattr(settings, "bridge_supported_chains", "chain-b, chain-c")
        _seed(engine, "chain-a", "0xsender", 10_000)

        transfer = bridge.initiate_transfer("chain-a", "chain-b", "0xsender", "0xrecipient", 1000)
        assert transfer.transfer_id
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer.transfer_id)
            assert record is not None
            assert record.status == "pending"
            assert record.target_chain == "chain-b"

    def test_empty_supported_list_allows_any_target(self, bridge, engine, production_env, monkeypatch):
        # Unconfigured bridge_supported_chains keeps the dev/test behaviour —
        # the gate only binds once the operator declares the served chains.
        monkeypatch.setattr(settings, "bridge_supported_chains", "")
        _seed(engine, "chain-a", "0xsender", 10_000)

        transfer = bridge.initiate_transfer("chain-a", "chain-b", "0xsender", "0xrecipient", 1000)
        assert transfer.transfer_id
