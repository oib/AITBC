"""BRIDGE-CHAIN-MISMATCH-NEVER-RECORDED-1 (#4757) — mismatch counter is wired.

``record_bridge_request_chain_mismatch`` / ``bridge_request_chain_mismatches_total``
shipped with the chain-isolation metrics but had zero production call sites, so
the ``BridgeRequestChainMismatch`` alert could never fire. The honest emitter is
the ``initiate_transfer`` admission gate: a lock request whose ``source_chain``
is not in this node's ``block_production_chains`` (while the node follows a
peer) is a misrouted request — it belongs on the source-chain producer — and
is refused before any funds move. These pins lock the counter to that refusal
and prove the matching-source path stays silent.
"""

from __future__ import annotations

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from aitbc_chain.base_models import CrossChainTransfer
from aitbc_chain.chain_isolation_metrics import bridge_request_chain_mismatches
from aitbc_chain.config import settings
from aitbc_chain.cross_chain.bridge import CrossChainBridge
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


def _mismatch_count(source: str, target: str, node: str) -> float:
    return bridge_request_chain_mismatches.labels(source_chain=source, target_chain=target, node=node)._value.get()


@pytest.fixture()
def follower_env(monkeypatch):
    """Pin the follower-shaped env the has_peer guard reads."""
    monkeypatch.delenv("AITBC_FORCE_ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.delenv("ENABLE_BLOCK_PRODUCTION", raising=False)
    monkeypatch.setattr(settings, "enable_block_production", True)
    monkeypatch.setattr(settings, "default_peer_rpc_url", "http://peer.invalid:8545")
    # conftest pins chain_id="bc-2.test"; this node produces chain-b only.
    monkeypatch.setattr(settings, "block_production_chains", "chain-b")
    return monkeypatch


class TestBridgeRequestChainMismatchMetric:
    def test_misrouted_lock_records_mismatch(self, bridge, engine, follower_env):
        _seed(engine, "chain-a", "0xsender", 10_000)
        before = _mismatch_count("chain-a", "chain-c", "bc-2.test")

        with pytest.raises(ValueError, match="not produced by this node"):
            bridge.initiate_transfer("chain-a", "chain-c", "0xsender", "0xrecipient", 1000)

        assert _mismatch_count("chain-a", "chain-c", "bc-2.test") == before + 1.0
        # The refusal still writes nothing — metric is observation, not admission.
        with Session(engine) as session:
            assert session.exec(select(CrossChainTransfer)).all() == []

    def test_produced_source_chain_stays_silent(self, bridge, engine, follower_env):
        _seed(engine, "chain-b", "0xsender", 10_000)
        before = _mismatch_count("chain-b", "chain-c", "bc-2.test")

        # chain-b is in block_production_chains, so the mismatch gate passes and
        # the lock proceeds exactly like the mempool-gate suite's producer case.
        transfer = bridge.initiate_transfer("chain-b", "chain-c", "0xsender", "0xrecipient", 1000)
        assert transfer.transfer_id

        assert _mismatch_count("chain-b", "chain-c", "bc-2.test") == before
