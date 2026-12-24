"""#5257 AUDIT-OPSSIGN-NONCE-REUSE-DURING-BUILD-1 — with the default pool
setting a nonce must never be given out twice while a block is being built.

The audit's repro: ``mempool_reservation_enabled`` defaulted off, so the
proposer's delete-on-read drain took a transaction out of the pool before
its block was agreed on. In that window the tx was neither in the pool nor
in a block, and the signer's nonce probe (``/rpc/mempool?nonce_view=true``,
#5222) could not see the slot as occupied — a second payment signed right
then was handed the same nonce (7,7 in the audit's table), and only one of
the two payments can ever seal.

The repair is the auditor-sanctioned default flip: the whole validator
fleet already ran the reservation drain armed via env, the machinery is
production-proven, and the config comment's original caution ("until an
operator arms this after the S3 parity legs") is spent. These pins cover
what the #1300 reservation suite does not: the *default-config* selection
path, where nobody pins the flag at all.
"""

from __future__ import annotations

import logging
import uuid

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.config import settings
from aitbc_chain.mempool import DatabaseMempool
from aitbc_chain.metadata import chain_metadata


def _tx(nonce: int, chain: str, sender: str = "0xsender") -> dict:
    return {
        "from": sender,
        "to": "0xrecipient",
        "amount": 5,
        "fee": 1,
        "nonce": nonce,
        "payload": {"to": "0xrecipient", "amount": 5},
        "type": "TRANSFER",
        "chain_id": chain,
        "signature": "0xsig",
    }


@pytest.fixture
def pool(tmp_path):
    p = DatabaseMempool(f"sqlite:///{tmp_path / 'mempool.db'}", max_size=100, min_fee=0)
    yield p
    p._engine.dispose()


@pytest.fixture
def chain() -> str:
    return "bw5257-" + uuid.uuid4().hex[:8]


@pytest.fixture
def chain_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    session = Session(engine)
    yield session
    session.close()


class _ProposerHost:
    """Minimal host for the real ``_select_transactions`` — the mixin method
    reads only ``self._config.chain_id`` and ``self._logger``. The method
    object is taken off the class unbound, so zero selection logic is
    reimplemented in the pin."""

    def __init__(self, chain_id: str):
        self._config = type("Cfg", (), {"chain_id": chain_id})()
        self._logger = logging.getLogger("test-5257")


def _select(host, session, mempool, max_txs=10, max_bytes=1_000_000, height=10):
    from aitbc_chain.consensus.poa_proposal_gates import _ProposalGatesMixin

    return _ProposalGatesMixin._select_mempool_txs(
        host,
        session,
        mempool,
        max_txs,
        max_bytes,
        reservation_owner="owner-a",
        reservation_proposer="0xp",
        reservation_height=height,
    )


def test_p1_the_default_arms_the_reservation():
    """The flip itself: the pydantic field default is ON. Read off the model
    class, not the settings singleton — a neighboring test's monkeypatch
    must not be able to launder a reverted default through this pin."""
    from aitbc_chain.config_node import NodeConfig

    assert NodeConfig.model_fields["mempool_reservation_enabled"].default is True
    # And the live singleton agrees in a composition where nobody pinned it.
    assert settings.mempool_reservation_enabled is True


def test_p2_default_selection_leaves_build_window_rows_visible(pool, chain, chain_session):
    """The audit's scenario at the selection layer, under default settings
    (this pin never touches the flag): payment selected for a block being
    built stays pooled and visible — the exact thing the legacy drain did
    not do."""
    payment = pool.add(_tx(7, chain), chain_id=chain)
    host = _ProposerHost(chain)
    selected, reserved = _select(host, chain_session, pool)
    assert payment in {t.tx_hash for t in selected}
    # Build-window visibility: the rows the proposer is about to build with
    # are still in the pool listing the nonce probe reads.
    pooled = pool.list_transactions(chain)
    assert payment in {t.tx_hash for t in pooled}
    # And the selection came back with reservation ownership — proof the
    # reservation branch ran, not the legacy drain.
    assert payment in reserved


def test_p3_nonce_probe_slots_stay_occupied_through_the_build_window(pool, chain, chain_session):
    """The audit's exact observable: after the first payment (nonce 7) is
    taken for block building, the occupied-slot view a signer derives its
    next nonce from still carries 7 — so the second payment is signed with
    8, never 7 again."""
    first = pool.add(_tx(7, chain), chain_id=chain)
    host = _ProposerHost(chain)
    _select(host, chain_session, pool)
    occupied = {int((t.content or {}).get("nonce", -1)) for t in pool.list_transactions(chain)}
    assert 7 in occupied
    # the signer's pick shape (#5222): lowest slot above the chain counter
    # not occupied in the mempool — with 7 occupied the pick is 8.
    assert min(n for n in range(7, 20) if n not in occupied) == 8
    assert first  # silence the unused binding — the hash is the row identity


def test_p4_explicit_off_still_drains_the_legacy_way(pool, chain, chain_session, monkeypatch):
    """The escape hatch: an operator who explicitly disarms the flag keeps
    the legacy delete-on-read drain — selection removes the rows. This is
    the behavior the default no longer provides, and it must stay available
    deliberately, never accidentally."""
    monkeypatch.setattr(settings, "mempool_reservation_enabled", False)
    payment = pool.add(_tx(7, chain), chain_id=chain)
    host = _ProposerHost(chain)
    selected, reserved = _select(host, chain_session, pool)
    assert payment in {t.tx_hash for t in selected}
    assert payment not in {t.tx_hash for t in pool.list_transactions(chain)}
    assert reserved == set()
