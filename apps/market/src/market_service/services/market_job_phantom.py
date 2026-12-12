"""Phantom-escrow absence proofs for the market job sweeper (#4558 r4).

Extracted from ``market_job_sweeper`` — the proof logic is a cohesive
chain-probe unit independent of sweep orchestration, and the sweeper
module itself sat at the 2000-line ceiling. Nothing here touches the
database or the sweeper's scan state: given an RPC client and a job,
answer one question — is this escrow provably a phantom, or could real
funds still be locked?
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


async def key_has_lock(rpc_client, job, key: str, buyer: str | None) -> bool | None:
    """Single-key lock probe, both legs (#4558 r4 extraction).

    True — a sealed or live-mempool ESCROW_LOCK exists under ``key``;
    False — proven absent under this key; None — a probe failed or the
    mempool leg is unprobeable (no buyer address / inconclusive
    pre-eviction window). Unknown is never absence.
    """
    try:
        lock_tx = await rpc_client.find_escrow_lock(key)
    # probe failure is "unknown", never "absent"
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "Escrow lock lookup for job %s key %s failed (%s); cannot confirm phantom state",
            job.id,
            key,
            e,
        )
        return None
    if lock_tx is not None:
        return True
    # Mempool leg: find_pending_escrow_locks carries the #4553
    # fail-closed semantics — it raises ChainProbeInconclusiveError
    # when the pre-eviction window is truncated or the node cannot
    # prove completeness, which is unknown like any probe failure. A
    # missing buyer address makes this leg unprobeable outright.
    if not buyer:
        return None
    try:
        pending_locks = await rpc_client.find_pending_escrow_locks(key, buyer)
    except Exception as e:  # noqa: BLE001
        logger.info(
            "Mempool lock probe for job %s key %s inconclusive (%s); phantom unproven, row stays escrowed",
            job.id,
            key,
            e,
        )
        return None
    if pending_locks:
        return True
    return False


async def phantom_lock_check(rpc_client, job, escrow_key: str) -> bool | None:
    """Chain-truth check for a locked-looking escrow past the bound.

    Returns True only when phantom is PROVEN: no sealed ESCROW_LOCK in
    chain history AND no live matching lock in the buyer-scoped mempool
    with the pre-eviction completeness metadata vouching for the window —
    under EVERY plausible key. False when a sealed or in-flight lock is
    found under any key; None when any probe failed or the mempool window
    is inconclusive — unknown is never absence, the row stays escrowed.

    The plausible-key set is the resolved on-chain key ``escrow_key``
    (#2851 alias-aware) plus, when distinct, the market job id itself
    (#4558 r4): the rows terminalized here are exactly the legacy/test/
    inconsistent residue class, so "the alias is the only possible key"
    is not an admissible invariant — a direct ESCROW_LOCK keyed by the
    job id is a real lock over real funds regardless of any alias claim.

    #4558 respin: the original check read the sealed table only. But
    escrow create explicitly funds against a mempool-held lock, so a
    payment could flip terminal-expired while its ESCROW_LOCK was still
    live in mempool — and when that lock later sealed, the mirror had
    left the scan set and the funds were orphaned.
    """
    keys: list[str] = []
    for candidate in (escrow_key, job.id):
        if candidate and candidate not in keys:
            keys.append(candidate)
    buyer = job.buyer_address
    if not buyer:
        logger.warning(
            "Escrowed job %s carries no buyer_address; cannot scope the mempool probe — phantom unprovable",
            job.id,
        )
    unknown = False
    for key in keys:
        # a failure under one key never pre-empts a decisive lock find
        # under another — the scan probes every plausible key regardless.
        result = await key_has_lock(rpc_client, job, key, buyer)
        if result is True:
            return False
        if result is None:
            unknown = True
    if unknown:
        return None
    return True
