"""#4522 pins — proposer canonicalizes same-sender nonce order at collection.

The incident: h23858 sealed two same-sender signed transfers in nonce-inverted
order. The proposer's conflict-aware execution applied them in valid order, but
the serialization preserved inverted arrival order — strict-replay catch-up
import then failed the inverted-first nonce and rejected the block the live
mesh had accepted. The fix orders nonce-enforced txs per-sender at collection
time so sealed order is always a valid application order.
"""

from __future__ import annotations

from typing import Any

from aitbc_chain.consensus.poa_proposal_gates import _ProposalGatesMixin

from .test_importer_recipient_precreation import ADDR_A, ADDR_B, KEY_A, _signed_tx

KEY_B = "0x" + "22" * 32


class _Tx:
    def __init__(self, tx_hash: str, content: dict[str, Any]):
        self.tx_hash = tx_hash
        self.content = content


def _mk(key: str, sender: str, nonce: int, tx_hash: str, **kw: Any) -> _Tx:
    return _Tx(tx_hash, _signed_tx(key, sender, nonce, tx_hash=tx_hash, **kw))


def _order(txs: list[_Tx]) -> list[int]:
    return [t.content["nonce"] for t in txs]


def _canon():
    # _canonicalize_enforced_nonce_order is instance-independent; invoke via a
    # minimal constructed object tree or unbound with a stub self.
    return _ProposalGatesMixin._canonicalize_enforced_nonce_order


class TestCanonicalOrder:
    def test_inverted_same_sender_signed_txs_are_reordered(self):
        a1 = _mk(KEY_A, ADDR_A, 1, "0x" + "aa" * 32)
        a0 = _mk(KEY_A, ADDR_A, 0, "0x" + "bb" * 32)
        out = _canon()([a1, a0], 24)
        assert _order(out) == [0, 1]
        assert out[0].tx_hash == a0.tx_hash and out[1].tx_hash == a1.tx_hash

    def test_correct_order_is_unchanged(self):
        a0 = _mk(KEY_A, ADDR_A, 0, "0x" + "aa" * 32)
        a1 = _mk(KEY_A, ADDR_A, 1, "0x" + "bb" * 32)
        out = _canon()([a0, a1], 24)
        assert [t.tx_hash for t in out] == [a0.tx_hash, a1.tx_hash]

    def test_cross_sender_relative_order_preserved(self):
        """A tx funding a later tx's sender must not jump it: positions are
        per-sender only."""
        b0 = _mk(KEY_B, ADDR_B, 0, "0x" + "cc" * 32)
        a1 = _mk(KEY_A, ADDR_A, 1, "0x" + "aa" * 32)
        a0 = _mk(KEY_A, ADDR_A, 0, "0x" + "bb" * 32)
        # b0 sits between A's inverted pair; the reorder must keep it there
        out = _canon()([a1, b0, a0], 24)
        assert [t.tx_hash for t in out] == [a0.tx_hash, b0.tx_hash, a1.tx_hash]

    def test_unsigned_txs_never_move(self):
        signed = _mk(KEY_A, ADDR_A, 5, "0x" + "aa" * 32)
        unsigned = _Tx("0x" + "dd" * 32, {"from": ADDR_A, "to": ADDR_B, "amount": 1, "nonce": 0, "type": "MESSAGE"})
        out = _canon()([unsigned, signed], 24)
        assert [t.tx_hash for t in out] == [unsigned.tx_hash, signed.tx_hash]

    def test_mixed_enforced_group_stays_untouched(self):
        """A sender group mixing signed and unsigned txs is not reordered —
        the override path derives ordering at apply time."""
        a1 = _mk(KEY_A, ADDR_A, 1, "0x" + "aa" * 32)
        unsigned = _Tx("0x" + "dd" * 32, {"from": ADDR_A, "to": ADDR_B, "amount": 1, "nonce": 0, "type": "MESSAGE"})
        a0 = _mk(KEY_A, ADDR_A, 0, "0x" + "bb" * 32)
        out = _canon()([a1, unsigned, a0], 24)
        assert [t.tx_hash for t in out] == [a1.tx_hash, unsigned.tx_hash, a0.tx_hash]

    def test_single_tx_per_sender_is_identity(self):
        a0 = _mk(KEY_A, ADDR_A, 0, "0x" + "aa" * 32)
        out = _canon()([a0], 24)
        assert out == [a0] or [t.tx_hash for t in out] == [a0.tx_hash]
