"""Submit-time binding of a paid escrow's ``chain_id`` to the served chain (#3394).

``/rpc/escrow/create`` always settles on the escrow node's primary chain
(``_chain_id()`` — the route takes no ``chain_id``), while the escrow row
stored whatever ``request.chain_id`` the caller sent. A mismatched value
sent every later probe — terminal-settle demotion, expire-sweep refund,
``/complete`` attestation — to the wrong chain: sealed settles read as
absent, refunds looped, and attestation verified 503 forever.
"""

from __future__ import annotations

import asyncio

from fastapi import HTTPException

from aitbc.aitbc_logging import get_logger

from .. import state
from ..config import settings
from ..models import TaskSubmission
from .chain_escrow import EscrowRPCError

logger = get_logger(__name__)


async def resolve_escrow_chain_id(request: TaskSubmission) -> str:
    """Return the chain a chain-anchored submission's escrow actually settles on.

    The node's ``/proposer`` answer is the authority: an explicit caller
    ``chain_id`` that differs is refused (400); an omitted one adopts the
    served chain rather than a possibly-stale ``DEFAULT_CHAIN_ID``; an
    unverifiable node refuses the submit (503) — a paid lock must never be
    submitted blind.
    """
    rpc = state.escrow_rpc
    if rpc is None:
        raise HTTPException(status_code=503, detail="Escrow settlement chain could not be resolved")
    try:
        info = await asyncio.to_thread(rpc.node_chain_info)
    except EscrowRPCError as e:
        # #3920: RPC error text can carry the node URL — log it, generic 503.
        logger.warning("Escrow chain verification failed: %s", e)
        raise HTTPException(status_code=503, detail="Cannot verify the escrow settlement chain") from None
    node_chain = info.get("chain_id")
    if not isinstance(node_chain, str) or not node_chain:
        raise HTTPException(status_code=503, detail="Escrow settlement chain could not be resolved")
    if request.chain_id and request.chain_id != node_chain:
        raise HTTPException(
            status_code=400,
            detail=f"chain_id {request.chain_id!r} is not the chain this escrow settles on ({node_chain})",
        )
    return node_chain


def paid_escrow_can_anchor(request: TaskSubmission) -> bool:
    """True when this submission's payment can produce an on-chain lock.

    Mirrors the gates in ``_create_task_escrow``/``_lock_escrow_on_chain``:
    only a payment carrying lock material against a live escrow RPC ever
    writes ``tx_hash_lock`` — and only ``tx_hash_lock`` rows probe the chain
    by ``entry.chain_id``.
    """
    payment = request.payment
    return bool(
        payment
        and settings.task_payment_escrow_enabled
        and state.payment_escrow is not None
        and state.escrow_rpc is not None
        and (payment.lock_tx or payment.lock_signature)
    )
