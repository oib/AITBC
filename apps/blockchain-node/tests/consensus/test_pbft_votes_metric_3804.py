"""#3804 — per-validator PBFT vote counter ``blockchain_pbft_votes_total``.

A live-but-silent validator is invisible until quorum loss; the counter gives
Prometheus a per-(chain, validator, phase) participation series. Pins:

* an intake-accepted PREPARE/COMMIT counts once for its sender;
* a duplicate drops before ``accepted`` and does not count again;
* the local validator's own sender at intake is skipped (its votes are
  counted at gossip publish — a looped-back self-delivery must not double);
* ``_send_to_validator`` counts a published vote, and only when a gossip
  backend exists (gossip-less test/simulation callers cannot inflate it);
* a full 4-validator round leaves prepare+commit series for every validator
  and a pre_prepare series only for the proposer.
"""

from __future__ import annotations

import secrets

import pytest

from aitbc_chain.consensus.pbft import PBFTConsensus, PBFTMessage, PBFTMessageType
from aitbc_chain.metrics import pbft_votes_total
from aitbc.crypto.signature_recovery import canonical_address

from .test_pbft import (
    _build_partitioned_nodes,
    _make_consensus,
    _partitioned_fixture,
    _prepare_data,
)


def _votes(chain_id: str, validator: str, phase: str) -> float:
    return pbft_votes_total.labels(chain=chain_id, validator=canonical_address(validator), phase=phase)._value.get()


def _commit_data(pbft: PBFTConsensus, sender: str, block_hash: str, view: int = 0, seq: int = 1) -> dict:
    """Unsigned-shape incoming COMMIT gossip payload (signatures off in conftest)."""
    return {
        "message_type": "commit",
        "sender": sender,
        "view_number": view,
        "sequence_number": seq,
        "digest": pbft.get_message_digest(block_hash, seq, view),
        "signature": "",
        "timestamp": 0.0,
        "block_hash": block_hash,
    }


@pytest.mark.asyncio
async def test_intake_prepare_and_commit_count_once_per_sender():
    chain = "test-pbft-metric-3804-intake"
    consensus = _make_consensus(4)
    pbft = PBFTConsensus(consensus, private_key="", chain_id=chain)
    member = list(consensus.validators.keys())[2]

    before_p = _votes(chain, member, "prepare")
    before_c = _votes(chain, member, "commit")
    await pbft.handle_incoming_message(_prepare_data(pbft, member, "0xblockA"))
    await pbft.handle_incoming_message(_commit_data(pbft, member, "0xblockA"))
    assert _votes(chain, member, "prepare") == before_p + 1
    assert _votes(chain, member, "commit") == before_c + 1

    # A gossip replay of the same prepare dies on the duplicate check before
    # ``accepted`` — the counter must not move a second time.
    await pbft.handle_incoming_message(_prepare_data(pbft, member, "0xblockA"))
    assert _votes(chain, member, "prepare") == before_p + 1


@pytest.mark.asyncio
async def test_own_sender_at_intake_is_not_counted():
    """Loopback safety: the local validator's votes are counted at publish,
    so an intake copy of its own sender must not add a second increment."""
    chain = "test-pbft-metric-3804-selfskip"
    consensus = _make_consensus(4)
    me = list(consensus.validators.keys())[0]
    pbft = PBFTConsensus(consensus, private_key="", chain_id=chain, local_validator=me)

    before = _votes(chain, me, "prepare")
    await pbft.handle_incoming_message(_prepare_data(pbft, me, "0xblockA"))
    assert _votes(chain, me, "prepare") == before


@pytest.mark.asyncio
async def test_send_to_validator_counts_only_with_backend():
    chain = "test-pbft-metric-3804-publish"
    consensus = _make_consensus(4)
    me = list(consensus.validators.keys())[0]
    msg = PBFTMessage(
        message_type=PBFTMessageType.PREPARE,
        sender=me,
        view_number=0,
        sequence_number=1,
        digest="0xd",
        signature="",
        timestamp=0.0,
        block_hash="0xblock",
    )

    class _Backend:
        def __init__(self) -> None:
            self.published = []

        async def publish(self, topic, data):
            self.published.append((topic, data))

    pbft = PBFTConsensus(consensus, private_key="", chain_id=chain, local_validator=me)
    backend = _Backend()
    pbft.set_gossip_backend(backend)

    before = _votes(chain, me, "prepare")
    await pbft._send_to_validator(msg)
    assert _votes(chain, me, "prepare") == before + 1
    assert len(backend.published) == 1

    # No gossip backend (unit-test / simulation shape): the send is a no-op
    # and must not fabricate participation.
    pbft_no_be = PBFTConsensus(consensus, private_key="", chain_id=chain, local_validator=me)
    before2 = _votes(chain, me, "prepare")
    await pbft_no_be._send_to_validator(msg)
    assert _votes(chain, me, "prepare") == before2


@pytest.mark.asyncio
async def test_full_round_leaves_series_for_every_validator():
    """End-to-end: one committed round gives every validator prepare+commit
    series and gives the proposer alone a pre_prepare series."""
    chain = "test-pbft-metric-3804-e2e"
    keypairs, shared, proposer_addr = _partitioned_fixture(chain)
    partitions = {addr: 0 for addr, _ in keypairs}
    _net, nodes = _build_partitioned_nodes(chain, keypairs, shared, partitions)

    block_hash = "0x" + secrets.token_hex(32)
    ok = await nodes[proposer_addr].propose_and_wait(proposer_addr, block_hash, timeout=5.0, sequence=1, view=0)
    assert ok is True

    for addr, _ in keypairs:
        assert _votes(chain, addr, "prepare") >= 1, f"missing prepare series for {addr}"
        assert _votes(chain, addr, "commit") >= 1, f"missing commit series for {addr}"
    assert _votes(chain, proposer_addr, "pre_prepare") >= 1
    for addr, _ in keypairs:
        if addr != proposer_addr:
            assert _votes(chain, addr, "pre_prepare") == 0
