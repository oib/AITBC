"""BRIDGE-LOCK-MEMPOOL-FANOUT-1 (#4034) — lock intake refuses unreachable mempools.

``initiate_transfer`` queues the BRIDGE_LOCK on the serving process's mempool
and bypasses REST peer fan-out, so the lock only seals when a producer reads
that same store. The intake gate added for #4034 refuses the lock — before any
debit — when the mempool is per-process and this process does not produce the
source chain; previously the sender was debited and the lock stranded
``pending`` forever.
"""

from __future__ import annotations


import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.base_models import CrossChainTransfer
from aitbc_chain.config import settings
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.cross_chain.bridge_transfer_intake import _local_mempool_reaches_producer
from aitbc_chain.mempool import DatabaseMempool, get_mempool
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
    """Pin the production flags the gate reads so host env cannot leak in."""
    monkeypatch.delenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.delenv("ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.setattr(settings, "enable_block_production", True)
    monkeypatch.setattr(settings, "block_production_chains", "")
    return monkeypatch


class TestLocalMempoolReachesProducer:
    def test_database_backend_always_reaches(self, production_env, monkeypatch):
        db_mempool = DatabaseMempool.__new__(DatabaseMempool)
        monkeypatch.setattr("aitbc_chain.mempool.get_mempool", lambda: db_mempool)
        monkeypatch.setattr(settings, "enable_block_production", False)
        assert _local_mempool_reaches_producer("chain-a") is True

    def test_memory_backend_non_producer_refused(self, production_env, monkeypatch):
        monkeypatch.setattr(settings, "enable_block_production", False)
        assert _local_mempool_reaches_producer("chain-a") is False

    def test_memory_backend_producer_all_chains(self, production_env):
        # block_production_chains empty means every supported chain.
        assert _local_mempool_reaches_producer("chain-a") is True

    def test_memory_backend_producer_listed_chain(self, production_env, monkeypatch):
        monkeypatch.setattr(settings, "block_production_chains", "chain-a, chain-b")
        assert _local_mempool_reaches_producer("chain-a") is True
        assert _local_mempool_reaches_producer("chain-c") is False

    def test_env_override_disables_production(self, production_env, monkeypatch):
        # The rpc unit's ENABLE_BLOCK_PRODUCTION=false override must win over
        # a block_production_chains entry that still names the chain.
        monkeypatch.setenv("ENABLE_BLOCK_PRODUCTION", "false")
        monkeypatch.setattr(settings, "block_production_chains", "chain-a")
        assert _local_mempool_reaches_producer("chain-a") is False


class TestInitiateTransferMempoolGate:
    def test_refuses_and_writes_nothing_when_unreachable(self, bridge, engine, production_env, monkeypatch):
        monkeypatch.setattr(settings, "enable_block_production", False)
        _seed(engine, "chain-a", "0xsender", 10_000)
        mempool = get_mempool()
        before = mempool.size("chain-a")

        with pytest.raises(ValueError, match="cannot reach a block producer"):
            bridge.initiate_transfer("chain-a", "chain-b", "0xsender", "0xrecipient", 1000)

        # No debit, no transfer row, no mempool entry — nothing was registered.
        assert _account(engine, "chain-a", "0xsender").balance == 10_000
        assert _account(engine, "chain-a", "0xsender").nonce == 0
        assert mempool.size("chain-a") == before
        with Session(engine) as session:
            assert session.exec(select(CrossChainTransfer)).all() == []

    def test_allows_when_process_produces(self, bridge, engine, production_env):
        _seed(engine, "chain-a", "0xsender", 10_000)
        transfer = bridge.initiate_transfer("chain-a", "chain-b", "0xsender", "0xrecipient", 1000)
        assert transfer.transfer_id
        with Session(engine) as session:
            record = session.get(CrossChainTransfer, transfer.transfer_id)
            assert record is not None
            assert record.status == "pending"
