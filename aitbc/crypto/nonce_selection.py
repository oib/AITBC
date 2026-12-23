"""Shared next-nonce selection for every signer (#5136).

#5084 taught three signers to fill the lowest hole in the pending range
instead of signing highest+1 — but the walk started at the lowest *waiting*
nonce, so a hole *before* the first waiting transaction stayed open. That is
the usual case: the oldest transaction is the one that expires or is
refused. The correct start is the account nonce itself: the first free slot
at or above it is the only slot that can both land immediately and seal
without waiting on anything else.
"""

from __future__ import annotations

from collections.abc import Iterable


def first_free_nonce(sealed_nonce: int, pending_nonces: Iterable[int]) -> int:
    """The first free slot at or above ``sealed_nonce``, skipping occupied ones.

    ``sealed_nonce`` is the account nonce the chain reports — slots below it
    can never be signed (the node refuses them as stale), so pending entries
    down there are dead weight and ignored. Anything at or above it that the
    mempool does not occupy is a slot the new signature can seal in order.
    """
    occupied = {n for n in pending_nonces if isinstance(n, int) and not isinstance(n, bool) and n >= sealed_nonce}
    nonce = sealed_nonce
    while nonce in occupied:
        nonce += 1
    return nonce
