"""#5087 pins — the escrow signer's nonce-refusal matcher must know the live refusal texts.

The node itself emits three nonce-refusal admission texts
(``transactions.py``): 'nonce slot (...) already occupied', 'stale nonce
for sender', 'nonce too far ahead for sender'. The escrow settlement
signer's matcher carried only the slot text and a legacy 'invalid nonce'
string — the two live drift refusals never recognized, so the retry path
that depends on recognizing them never fires: a release/resubmit that
hits a stale-nonce or too-far-ahead refusal is treated as an unknown
failure instead of a recoverable nonce conflict. The coordinator copies
were fixed in #5054; this one never got the same update.
"""

from __future__ import annotations

from unittest.mock import MagicMock

# import order matters: the helpers module circularly depends on the parent
import aitbc_chain.rpc.escrow_routes  # noqa: F401
import aitbc_chain.rpc.escrow_routes_helpers as helpers


def _resp(text: str) -> MagicMock:
    r = MagicMock()
    r.text = text
    return r


def test_stale_nonce_refusal_is_recognized() -> None:
    """Attack pin: the node's own 'stale nonce for sender' text."""
    assert helpers._is_nonce_refusal(_resp("stale nonce for sender '0xabc' on chain 'bc-2': expected 8, got 5"))


def test_too_far_ahead_refusal_is_recognized() -> None:
    """Attack pin: the node's own 'nonce too far ahead for sender' text."""
    assert helpers._is_nonce_refusal(_resp("nonce too far ahead for sender '0xabc' on chain 'bc-2': expected 5, got 9"))


def test_slot_conflict_still_recognized() -> None:
    """Control: the slot-conflict text never stopped matching."""
    assert helpers._is_nonce_refusal(_resp("nonce slot (0xabc, 7) already occupied by 0xdef with fee 5 >= 3"))


def test_legacy_invalid_nonce_still_recognized() -> None:
    """Control: the legacy text stays for mixed-fleet nodes."""
    assert helpers._is_nonce_refusal(_resp("Invalid nonce"))


def test_unrelated_errors_are_not_nonce_refusals() -> None:
    """Control: unrelated failures must not masquerade as recoverable nonce conflicts."""
    assert not helpers._is_nonce_refusal(_resp("insufficient balance for transfer"))
    assert not helpers._is_nonce_refusal(_resp("mempool full"))
    assert not helpers._is_nonce_refusal(_resp("internal error"))
