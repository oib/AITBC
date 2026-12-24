"""AIT refund lane for failed/errored bridge withdrawals (#3330 split).

Extracted from ``bridge_withdraw_monitor`` under the module-size ratchet —
the monitor crossed 2000 lines once the serial respin cluster landed. Each
function resolves monitor-owned symbols (env globals, locks, DB helpers,
``resolve_chain_id``) through a lazy module import at call time: tests
monkeypatch ``monitor_env.*`` and those patches must keep intercepting the
refund path exactly as before, and a top-level monitor import here would
make the two modules circular.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from decimal import Decimal
from typing import Any

import httpx

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


async def _refund_nonce() -> int:
    """Next free AIT-chain nonce for the refund sender.

    ``max(sealed account nonce, highest pending mempool nonce + 1)`` — the
    sealed nonce alone collides for every refund queued in one pass
    (#2917). A mempool probe miss degrades to the sealed nonce; the
    one-shot nonce-refusal retry in ``_submit_bridge_refund`` covers that
    window. The account read stays strict: without it there is no nonce
    to sign at all.
    """
    from . import bridge_withdraw_monitor as wdm

    async with httpx.AsyncClient(timeout=10.0) as client:
        account_resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/account/{wdm.GENESIS_WALLET_ADDRESS}")
        account_resp.raise_for_status()
        # #3044: the account read stays strict — a malformed 200 has no
        # nonce to sign at all, so refuse rather than fabricate 0 (which
        # would sign a doomed refund envelope).
        sealed = wdm.require_account_nonce(account_resp.json(), context=wdm.GENESIS_WALLET_ADDRESS)
        from .bridge_withdraw_shared import pending_mempool_txs

        try:
            pending_txs, probe_error = await pending_mempool_txs(
                client.get,
                base_url=wdm.BLOCKCHAIN_RPC_URL,
                chain_id=wdm.resolve_chain_id(),
                limit=wdm._REFUND_MEMPOOL_LIMIT,
                timeout=None,  # the AsyncClient already carries the 10s timeout
                sender=wdm.GENESIS_WALLET_ADDRESS,
            )
        except wdm._OPS_ERRORS as e:
            pending_txs, probe_error = None, e
        if pending_txs is None:
            logger.warning("Refund nonce mempool probe failed for %s: %s", wdm.GENESIS_WALLET_ADDRESS, probe_error)
            return sealed

    sender = (wdm.GENESIS_WALLET_ADDRESS or "").lower()
    pending: list[int] = []
    for tx in pending_txs:
        if not isinstance(tx, dict):
            continue
        if str(tx.get("from") or tx.get("sender") or "").lower() != sender:
            continue
        nonce = tx.get("nonce")
        if isinstance(nonce, int) and not isinstance(nonce, bool):
            pending.append(nonce)
    if pending:
        # #5136: the first free slot at or above the sealed nonce — a hole
        # before the first waiting entry is the only slot that can land.
        from aitbc.crypto.nonce_selection import first_free_nonce

        return first_free_nonce(sealed, pending)
    return sealed


def _compute_tx_hash(tx: dict[str, Any]) -> str:
    """Deterministic AIT tx hash — mirrors the node's mempool_common.

    compute_tx_hash: sha256 over the canonical JSON of the full signed
    transaction body. Persisting it before broadcast gives the refund
    lane the same intent-before-send evidence the ETH release has (#3330).
    """
    canonical = json.dumps(tx, sort_keys=True, separators=(",", ":")).encode()
    return f"0x{hashlib.sha256(canonical).hexdigest()}"


def _refund_nonce_refusal(exc: BaseException) -> bool:
    """True when the node refused the refund on a nonce-slot problem — the
    one admission failure a freshly probed nonce can fix."""
    from . import bridge_withdraw_monitor as wdm

    text = str(exc).lower()
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            detail = response.json().get("detail")
        except wdm._OPS_ERRORS:
            detail = None
        if detail:
            text = f"{text} {str(detail).lower()}"
    return "nonce" in text


async def _submit_bridge_refund(
    recipient: str,
    amount_ait: Decimal,
    *,
    on_intent: Any = None,
    withdrawal: str | None = None,
) -> str:
    """Submit the refund transaction returning AIT to the user.

    ``on_intent`` (#3330) is invoked with the deterministic tx hash and the
    full signed envelope after each signing attempt and before the POST —
    the caller persists both so a timeout-after-acceptance or a post-submit
    crash leaves the exact bytes on the row for the resume pass (#5011).
    Returning False aborts the broadcast: the row moved on and paying it
    would double-refund."""
    from . import bridge_withdraw_monitor as wdm

    if not wdm.GENESIS_WALLET_ADDRESS or not wdm.GENESIS_WALLET_PRIVATE_KEY:
        raise RuntimeError("GENESIS_WALLET_ADDRESS/PRIVATE_KEY not configured")

    # #5030: the refund lane signs TRANSFERs from GENESIS_WALLET_ADDRESS —
    # the same nonce-space collision the auto-mint refuses when the bridge
    # monitor's payout account is the same key (#2831). The mint side has
    # the guard; the refund side did not, so both services could sign the
    # same nonce and burn each other's envelopes. Fail closed the same
    # way: the refund retries on the monitor's own passes, and the fix is
    # splitting the accounts — never signing blind. An unreadable state
    # table (None) cannot prove the accounts differ, so it refuses too.
    from .bridge_monitor import _shared_payout_account

    shared = _shared_payout_account(wdm.GENESIS_WALLET_ADDRESS)
    if shared is not False:
        raise RuntimeError(
            "refund refused: GENESIS_WALLET_ADDRESS is the bridge-monitor payout account "
            "(or the monitor state is unreadable) — shared nonce space with no cross-service "
            "serialization; split the accounts or run one watcher"
        )

    from eth_keys import keys as eth_keys
    from eth_utils import keccak

    value = wdm.ait_to_units(amount_ait)
    fee = wdm.ait_to_units(wdm._REFUND_FEE_AIT)

    tx_payload: dict[str, Any] = {
        # An ordinary spend out of the funding wallet: TRANSFER debits it and
        # credits the user. The BRIDGE_* credit types are issued inside the
        # node and are refused at public transaction intake.
        "type": "TRANSFER",
        "chain_id": wdm.resolve_chain_id(),
        "from": wdm.canonical_address(wdm.GENESIS_WALLET_ADDRESS),
        "to": wdm.canonical_address(recipient),
        "amount": value,
        "fee": fee,
        "payload": {"amount": value, "reason": "bridge_withdrawal_failed", "withdrawal": withdrawal},
    }

    private_key_hex = (
        wdm.GENESIS_WALLET_PRIVATE_KEY[2:]
        if wdm.GENESIS_WALLET_PRIVATE_KEY.startswith("0x")
        else wdm.GENESIS_WALLET_PRIVATE_KEY
    )
    private_key = eth_keys.PrivateKey(bytes.fromhex(private_key_hex))

    # The nonce sits inside the signature, so each attempt re-reads the
    # pending-aware floor and re-signs. The lock keeps concurrent in-process
    # refund lanes (resume pass, rejected-row sweep, release-failure path)
    # from probing the same floor simultaneously; cross-process callers are
    # covered by the mempool floor itself plus the nonce-refusal retry.
    async with wdm._REFUND_NONCE_LOCK:
        last_error: BaseException | None = None
        for _attempt in range(wdm._REFUND_NONCE_ATTEMPTS):
            tx_payload["nonce"] = await wdm._refund_nonce()
            unsigned = {k: v for k, v in tx_payload.items() if k != "signature"}
            message = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
            signature = private_key.sign_msg_hash(keccak(message))
            tx_payload["signature"] = signature.to_bytes().hex()

            if on_intent is not None:
                # #3330: persist the deterministic envelope hash BEFORE the
                # POST — a timeout after node acceptance or a stop leaves
                # 'failed' WITH refund_tx_hash, so refund-retry can prove
                # the refund exists on chain instead of paying twice.
                # #5011: the full signed envelope persists beside the hash,
                # so an interrupted refund is finished by re-sending the
                # identical bytes — never by signing a second envelope.
                if not on_intent(wdm._compute_tx_hash(tx_payload), dict(tx_payload)):
                    raise RuntimeError("refund intent persist lost CAS — row moved on; refund not broadcast")

            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.post(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transaction", json=tx_payload)
                    response.raise_for_status()
                    result = response.json()
                tx_hash = str(result.get("transaction_hash") or result.get("tx_hash") or "")
                if not tx_hash:
                    raise ValueError(f"No tx hash returned: {result}")
                return tx_hash
            except wdm._OPS_ERRORS as e:
                last_error = e
                if not wdm._refund_nonce_refusal(e) or _attempt == wdm._REFUND_NONCE_ATTEMPTS - 1:
                    raise
        raise last_error if last_error is not None else RuntimeError("refund submission failed")


async def _rebroadcast_refund_envelope(envelope: dict[str, Any]) -> str:
    """Re-POST the exact stored refund envelope bytes (#5011).

    Byte-identical re-sends can never double-pay: the node admits a
    duplicate hash as a silent no-op, and no second signature ever exists.
    """
    from . import bridge_withdraw_monitor as wdm

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transaction", json=envelope)
        response.raise_for_status()
        result = response.json()
    return str(result.get("transaction_hash") or result.get("tx_hash") or "")


async def _finish_recorded_refund(
    ait_tx_hash: str,
    row: dict[str, Any],
) -> tuple[str, bool] | None:
    """#5011: finish the refund intent already recorded on the row, or None
    when no finish was possible and the row must be left for the operator.

    Returns ``(hash, sealed)``: ``sealed`` True means the chain proves the
    refund confirmed in a block — the caller may write 'refunded' (#5109:
    admission alone never earns the status); False means the envelope was
    re-sent byte-identically and is merely in flight — the caller writes
    nothing, so the row stays in the resume list until the seal.

    Never signs anything. The verdict ladder for the recorded hash:

    - confirmed+sealed on chain -> adopt: the refund already paid; the
      caller writes 'refunded' with the recorded hash, no re-broadcast.
    - pending/absent -> re-send the stored envelope bytes. Absence means
      the broadcast never landed anywhere (single canonical mempool), and
      a byte-identical re-send of an in-flight one is a server-side no-op.
    - rejected -> the envelope is durably dead; replacing it is the
      operator lane's probe-driven judgment (#4428), never automatic.
    - unclassifiable -> absence must be proven, never assumed: leave.

    A row with a hash but no envelope (pre-#5011 shape) can be adopted
    when sealed but is otherwise left — re-signing blind is exactly the
    double-refund this row closes. Probe transport errors raise: the
    caller's failure path parks the row with its intent intact, and the
    resume pass retries on the next pass.
    """
    from . import bridge_withdraw_monitor as wdm

    recorded = str(row.get("refund_tx_hash") or "")
    if not recorded:
        return None
    sealed = await wdm._fetch_withdraw_tx(recorded)
    tx_status = (sealed or {}).get("status")
    if sealed and tx_status == "confirmed" and sealed.get("block_height") is not None:
        logger.info("Adopting chain-sealed refund %s for withdrawal %s", recorded, ait_tx_hash)
        return (recorded, True)
    if sealed and tx_status == "rejected":
        logger.error(
            "Recorded refund %s for withdrawal %s is rejected on chain — dead envelope; "
            "operator refund-retry owns replacement",
            recorded,
            ait_tx_hash,
        )
        return None
    if sealed and tx_status not in (None, "pending") and sealed.get("state") != "pending":
        logger.error(
            "Recorded refund %s for withdrawal %s has unclassifiable chain status %r — refusing to finish blind",
            recorded,
            ait_tx_hash,
            tx_status,
        )
        return None

    envelope_json = row.get("refund_envelope")
    if not envelope_json:
        logger.warning(
            "Withdrawal %s carries refund hash %s but no stored envelope (pre-#5011 row) — "
            "leaving for the operator's probe-driven refund-retry",
            ait_tx_hash,
            recorded,
        )
        return None
    try:
        envelope = json.loads(envelope_json)
    except (RecursionError, ValueError):
        logger.error("Withdrawal %s refund envelope is unparseable — refusing to finish blind", ait_tx_hash)
        return None
    if not isinstance(envelope, dict) or wdm._compute_tx_hash(envelope) != recorded:
        logger.error(
            "Withdrawal %s refund envelope does not hash to the recorded %s — refusing to finish blind",
            ait_tx_hash,
            recorded,
        )
        return None
    rebroadcast = await _rebroadcast_refund_envelope(envelope)
    if rebroadcast and rebroadcast != recorded:
        raise RuntimeError(
            f"rebroadcast of refund {recorded} acknowledged as {rebroadcast} — hash mismatch, not writing completion"
        )
    logger.info("Re-sent recorded refund envelope %s for withdrawal %s", recorded, ait_tx_hash)
    return (recorded, False)


_REFUND_SCAN_PAGE = 500
_REFUND_SCAN_MAX_PAGES = 20


async def _refund_scan_page(wdm: Any, sender: str, before_id: int | None) -> list[dict[str, Any]]:
    """One newest-first page of the refund sender's chain transfers.
    Raises RuntimeError on any transport or shape failure — the scan's
    completeness proof depends on every page answering."""
    params: dict[str, Any] = {"sender": sender, "limit": _REFUND_SCAN_PAGE}
    if before_id is not None:
        params["before_id"] = before_id
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transactions", params=params)
            if resp.status_code != 200:
                raise RuntimeError(f"refund scan page query status {resp.status_code}")
            body = resp.json()
    except (httpx.HTTPError, ValueError, TypeError) as e:
        raise RuntimeError(f"refund scan page query failed: {e}") from e
    rows = body.get("transactions") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        rows = body if isinstance(body, list) else []
    return rows


def _refund_scan_row_verdict(row: dict[str, Any], ait_tx_hash: str, sender: str) -> str:
    """What one chain row means for the refund scan: 'match' (the proven
    sealed-confirmed refund), 'inconclusive' (a reference-carrying row
    whose seal state is undecidable — the scan must fail closed), or
    'skip' (wrong reference, foreign sender, or sealed-failed — no value
    moved).

    The sender check is defense in depth beyond the server-side filter:
    only a transfer FROM the refund account can be this row's refund — a
    user-crafted transfer carrying someone else's withdrawal reference
    must never be adopted (the victim would never be refunded).
    Case-insensitive, like the chain's own matching.
    """
    payload = row.get("payload") or {}
    if str(payload.get("withdrawal") or "") != ait_tx_hash:
        return "skip"
    row_sender = str(row.get("sender") or row.get("from") or "")
    if row_sender.lower() != sender.lower():
        return "skip"
    if row.get("block_height") is None or str(row.get("status") or "").lower() in ("pending", ""):
        return "inconclusive"
    if str(row.get("status") or "").lower() == "confirmed":
        return "match"
    return "skip"  # sealed-failed: no value moved


async def _pool_refund_waiting(wdm: Any, ait_tx_hash: str) -> bool | None:
    """#5218: is a refund for this withdrawal waiting in the mempool?

    True — a reference-matching transfer FROM the refund account is
    pending: the first refund is in flight and a second envelope would
    double-pay. False — the pool view is proven free of one. None — the
    probe missed: absence is unproven and the caller must put the row
    off, exactly as a scan failure fails closed. The reference is the
    exact ``payload.withdrawal`` the refund lane signs into every
    envelope, and the sender check mirrors the sealed scan: a crafted
    reference-carrier from anyone else must never freeze the lane.
    """
    from .bridge_withdraw_shared import pending_mempool_txs

    sender = (wdm.GENESIS_WALLET_ADDRESS or "").lower()
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            pending_txs, probe_error = await pending_mempool_txs(
                client.get,
                base_url=wdm.BLOCKCHAIN_RPC_URL,
                chain_id=wdm.resolve_chain_id(),
                limit=wdm._REFUND_MEMPOOL_LIMIT,
                timeout=None,  # the AsyncClient already carries the 10s timeout
                sender=wdm.GENESIS_WALLET_ADDRESS,
            )
        except wdm._OPS_ERRORS as e:
            pending_txs, probe_error = None, e
    if pending_txs is None:
        logger.warning("Withdrawal %s refund pool probe unreadable: %s — putting the row off", ait_tx_hash, probe_error)
        return None
    for tx in pending_txs:
        if not isinstance(tx, dict):
            continue
        payload = tx.get("payload") or {}
        if str(payload.get("withdrawal") or "") != ait_tx_hash:
            continue
        row_sender = str(tx.get("sender") or tx.get("from") or "").lower()
        if row_sender != sender:
            continue
        return True
    return False


async def _scan_sealed_refund(wdm: Any, ait_tx_hash: str) -> str | None:
    """Exact-reference scan of the refund sender's chain history for a
    sealed-confirmed refund of this withdrawal (#5092). Returns the chain
    tx hash on a proven match, None when absence is proven within the scan
    budget. RAISES on transport failure, budget exhaustion, or a
    reference-carrying row whose seal state is undecidable — absence must
    be proven, never assumed: a restored ledger's rows are exactly the
    intent-less shape that reaches the fresh-sign path, and signing there
    without proof is the double refund.

    A sealed-FAILED reference match is not payment (no value moved) and
    does not count; an unsealed one may still land and is inconclusive.
    """
    # deferred — the file's bridge-import pattern
    from .bridge_withdraw_shared import ref_carrier_provably_dead, scan_counter_snapshot

    sender = (wdm.GENESIS_WALLET_ADDRESS or "").lower()
    # #5217: the counter snapshot comes FIRST — before the first list page —
    # so a carrier sealing mid-scan either already shows confirmed in the
    # list (adopted) or predates the snapshot (a live slot, never dead).
    counter = await scan_counter_snapshot(sender)
    before_id: int | None = None
    for _page in range(_REFUND_SCAN_MAX_PAGES):
        rows = await _refund_scan_page(wdm, sender, before_id)
        if not rows:
            return None  # empty page — bottom proven
        ids: list[int] = []
        for row in rows:
            tx_id = row.get("transaction_id")
            if isinstance(tx_id, int):
                ids.append(tx_id)
            verdict = _refund_scan_row_verdict(row, ait_tx_hash, sender)
            if verdict == "inconclusive":
                # #5199: a carrier whose nonce slot is consumed can never
                # seal — dead carriers are not evidence; everything
                # unproven keeps failing closed.
                if not await ref_carrier_provably_dead(row, counter):
                    raise RuntimeError(f"refund scan: reference-carrying tx {row.get('tx_hash')} is not sealed — inconclusive")
            if verdict == "match":
                return str(row.get("tx_hash") or row.get("hash") or "")
        if len(rows) < _REFUND_SCAN_PAGE:
            return None  # short page at the bottom of history
        if not ids:
            raise RuntimeError("refund scan page lacks transaction_id cursors — completeness unproven")
        before_id = min(ids)
    raise RuntimeError(f"refund scan exceeded {_REFUND_SCAN_MAX_PAGES} pages — absence unproven, refusing")


async def _adopt_probed_refund(
    wdm: Any,
    chain_probe: Any,
    ait_tx_hash: str,
    reason: str,
    expected_statuses: Collection[str] | None,
) -> bool:
    """Operator lane (#3330): adopt the refund the probe found on chain
    instead of paying a second time. True when the row was adopted (or
    moved on) and the caller must stop; False when the probe proved
    absence and the broadcast path continues.

    The probe contract is ``(hash, sealed)`` (#5109): a SEALED refund is
    adopted as 'refunded' — the only writer of that status, since it
    means sealed. A merely POOLED refund is adopted as the row's refund
    intent instead: the resume list owns its finishing, the seal earns
    the status, and a drop is re-sent rather than stranded. The intent
    write never clobbers a stored envelope for the same hash — the
    byte-exact re-send capability is the lane's core asset."""
    found = await chain_probe()
    if not found:
        return False
    found_hash, sealed = found
    if sealed:
        if wdm.update_withdrawal_status(
            ait_tx_hash, "refunded", refund_tx_hash=found_hash, error=reason, expected_statuses=expected_statuses
        ):
            logger.info("Adopted existing refund %s for withdrawal %s", found_hash, ait_tx_hash)
        else:
            logger.warning(
                "Withdrawal %s refund adoption (%s) lost CAS — row moved on",
                ait_tx_hash,
                found_hash,
            )
        return True
    row = wdm.get_withdrawal_by_ait_tx_hash(ait_tx_hash) or {}
    if str(row.get("refund_tx_hash") or "") == found_hash and row.get("refund_envelope"):
        logger.info(
            "Withdrawal %s already tracks pooled refund %s with its envelope — nothing to adopt", ait_tx_hash, found_hash
        )
        return True
    if wdm.set_withdrawal_refund_intent(ait_tx_hash, found_hash, "", expected_statuses=expected_statuses):
        logger.info(
            "Adopted pooled refund %s as withdrawal %s's refund intent — the resume list owns it until the seal (#5109)",
            found_hash,
            ait_tx_hash,
        )
    else:
        logger.warning("Withdrawal %s pooled-refund intent adoption (%s) lost CAS — row moved on", ait_tx_hash, found_hash)
    return True


async def _sign_fresh_refund(
    wdm: Any, ait_tx_hash: str, user: str, gross_ait: Decimal, expected_statuses: Collection[str] | None
) -> str:
    """Sign and broadcast a fresh refund for a row proven unpaid on chain.

    #5011: the intent write carries the full signed envelope beside its
    hash, overwriting any dead predecessor — the only overwriter is this
    lane's own nonce-refusal retry or the operator's deliberate
    replacement, both after the earlier envelope provably never entered
    the mempool.
    """

    def _persist_refund_intent(tx_hash: str, envelope: dict[str, Any]) -> bool:
        written: bool = wdm.set_withdrawal_refund_intent(
            ait_tx_hash,
            tx_hash,
            json.dumps(envelope, sort_keys=True),
            expected_statuses=expected_statuses,
        )
        return written

    submitted: str = await wdm._submit_bridge_refund(user, gross_ait, on_intent=_persist_refund_intent, withdrawal=ait_tx_hash)
    return submitted


async def _adopt_chain_sealed_refund(
    wdm: Any, ait_tx_hash: str, reason: str, expected_statuses: Collection[str] | None
) -> bool:
    """#5092: scan chain truth before a fresh refund signature. True means
    the caller must stop — either the refund is proven sealed and the row
    adopted it (critical alert: the adoption is the restore detector), or
    the scan is inconclusive and signing is refused (fail closed). False
    means absence is proven and the fresh-sign path may proceed.

    The reference is exact (payload.withdrawal), so chain truth decides.

    #5218: chain truth includes the pool, and the pool MUST be read first.
    The sealed list alone never sees the first refund while it waits in
    the mempool — the scan would prove a false absence and the stepped
    nonce lets both envelopes seal. The ordering is the race: a refund
    that leaves the pool and seals inside this check is caught by the
    sealed list read behind it, while a still-pooled one is caught here —
    the reverse order can miss it in both. A waiting or unreadable pool
    puts the row off (True — the caller stops); it never proves absence.
    """
    waiting = await _pool_refund_waiting(wdm, ait_tx_hash)
    if waiting is not False:
        if waiting is True:
            logger.info(
                "Withdrawal %s refund already waits in the pool — putting the row off rather than double-paying",
                ait_tx_hash,
            )
        return True
    try:
        existing = await _scan_sealed_refund(wdm, ait_tx_hash)
    except RuntimeError as e:
        logger.error("Withdrawal %s refund scan inconclusive — refusing to sign fresh: %s", ait_tx_hash, e)
        return True
    if not existing:
        return False
    if wdm.update_withdrawal_status(
        ait_tx_hash, "refunded", refund_tx_hash=existing, error=reason, expected_statuses=expected_statuses
    ):
        logger.critical(
            "ALERT: withdrawal %s refund already sealed on chain as %s — adopted instead of "
            "re-paying; the ledger was restored from before the refund. Hold and reconcile "
            "per the restore runbook",
            ait_tx_hash,
            existing,
        )
    else:
        logger.warning("Withdrawal %s refund adoption (%s) lost CAS — row moved on", ait_tx_hash, existing)
    return True


# #5067: consecutive pre-intent refund failures per withdrawal, in-memory —
# the retry itself is the correctness mechanism (the pass re-selects the row
# every poll), the count only decides when a persistently failing row
# escalates from routine per-pass error lines to the incident alert. Process
# restart resets the count: acceptable for a signal, never for money.
_refund_failure_counts: dict[str, int] = {}
_REFUND_FAILURE_ALERT_AT = 5


def _note_refund_failure(ait_tx_hash: str) -> int:
    count = _refund_failure_counts.get(ait_tx_hash, 0) + 1
    _refund_failure_counts[ait_tx_hash] = count
    return count


def _clear_refund_failures(ait_tx_hash: str) -> None:
    _refund_failure_counts.pop(ait_tx_hash, None)


def _record_refund_error_outcome(
    wdm: Any,
    ait_tx_hash: str,
    error: BaseException,
    expected_statuses: Collection[str] | None,
) -> None:
    """#5067: the ops-error outcome — retry-shaped, never terminal. Counts
    the consecutive failures for the incident alert, then writes exactly
    what the row's intent state calls for."""
    count = _note_refund_failure(ait_tx_hash)
    if count == _REFUND_FAILURE_ALERT_AT:
        logger.critical(
            "ALERT: withdrawal %s refund failed %s consecutive times without signing — "
            "the row retries every pass but is not converging; check the refund lane "
            "(rpc reachability, nonce space, payout-account split) before the user is left waiting",
            ait_tx_hash,
            count,
        )
    row = wdm.get_withdrawal_by_ait_tx_hash(ait_tx_hash) or {}
    if row.get("refund_tx_hash"):
        # The intent persisted before the error — the documented
        # timeout-after-acceptance park shape (#5011): 'failed' carrying
        # the envelope, finished by the resume pass byte-identically.
        if not wdm.update_withdrawal_status(
            ait_tx_hash, "failed", error=f"refund failed: {error}", expected_statuses=expected_statuses
        ):
            logger.warning("Withdrawal %s 'failed' write lost CAS — row moved on", ait_tx_hash)
        return
    # Nothing was signed — the status stays so the owing pass retries.
    # The error still lands on the row for observability, through a
    # same-status write that changes nothing else.
    current = str(row.get("status") or "")
    if current:
        wdm.update_withdrawal_status(ait_tx_hash, current, error=f"refund failed: {error}", expected_statuses={current})


async def _refund_withdrawal(
    ait_tx_hash: str,
    user: str,
    gross_ait: Decimal,
    reason: str,
    *,
    expected_statuses: Collection[str] | None = None,
    chain_probe: Any = None,
) -> None:
    """Issue the AIT refund and update the withdrawal record.

    ``expected_statuses`` is the CAS predicate (#1918): the status the row
    held when this pass read it — a row another writer already moved must
    not be flipped to refunded/failed by a stale pass.

    #3330: the whole probe→intent→submit section runs under the release
    file lock so a monitor refund and an operator refund-retry can never
    interleave. ``chain_probe`` (operator retry only) returns the hash of
    an already-landed matching refund TRANSFER — the row adopts it as
    'refunded' instead of paying a second time. The deterministic refund
    envelope hash is persisted BEFORE broadcast, so a timeout-after-
    acceptance still leaves refund_tx_hash on the row."""
    from . import bridge_withdraw_monitor as wdm

    try:
        async with wdm._eth_release_file_lock():
            if chain_probe is not None and await _adopt_probed_refund(
                wdm, chain_probe, ait_tx_hash, reason, expected_statuses
            ):
                return
            refund_tx_hash: str | None = None
            refund_sealed = False
            if chain_probe is None:
                # #5011: a row already carrying a refund intent is FINISHED,
                # never re-signed — a stop after the first broadcast must not
                # produce a second envelope at a fresh nonce (the double
                # refund of the row card). The operator lane (chain_probe)
                # keeps its probe-driven replacement judgment; when it does
                # sign fresh, the intent persist below replaces the dead
                # envelope atomically.
                row = wdm.get_withdrawal_by_ait_tx_hash(ait_tx_hash) or {}
                if row.get("refund_tx_hash"):
                    finished = await _finish_recorded_refund(ait_tx_hash, row)
                    if finished is None:
                        # rejected-dead, unclassifiable, legacy hash-only, or
                        # corrupt intent — leave the row as it is; the error
                        # log already fired. Never sign blind.
                        return
                    refund_tx_hash, refund_sealed = finished
            if refund_tx_hash is None:
                # #5011: the intent write now carries the full signed envelope
                # beside its hash, overwriting any dead predecessor — the only
                # overwriter is this lane's own nonce-refusal retry or the
                # operator's deliberate replacement, both after the earlier
                # envelope provably never entered the mempool.

                # #5092: an intent-less row is not proof the refund never
                # started — a restored ledger is exactly that shape with the
                # refund already sealed on chain.
                if await _adopt_chain_sealed_refund(wdm, ait_tx_hash, reason, expected_statuses):
                    return
                refund_tx_hash = await _sign_fresh_refund(wdm, ait_tx_hash, user, gross_ait, expected_statuses)
        # #5109: 'refunded' means sealed. A refund merely admitted to the
        # pool — fresh-signed just now, or re-sent byte-identically — is in
        # flight, not paid: writing the status here stranded the row out of
        # every automatic pass, and a dropped envelope left the user with
        # neither ETH nor AIT while nothing would ever send it again. The
        # in-flight row writes nothing: it keeps its resumable status and
        # its stored intent, the resume pass re-sends exactly the same
        # envelope bytes, and the seal — observed by a later finish pass —
        # is what earns 'refunded'.
        if not refund_sealed:
            logger.info(
                "Refund %s for withdrawal %s in flight — row stays in the resume list until the envelope seals (#5109)",
                refund_tx_hash,
                ait_tx_hash,
            )
            return
        if wdm.update_withdrawal_status(
            ait_tx_hash, "refunded", refund_tx_hash=refund_tx_hash, error=reason, expected_statuses=expected_statuses
        ):
            _clear_refund_failures(ait_tx_hash)
            logger.info(
                "Refunded %s AIT to %s for failed withdrawal %s (refund tx: %s)",
                gross_ait,
                user,
                ait_tx_hash,
                refund_tx_hash,
            )
        else:
            logger.warning(
                "Withdrawal %s refund broadcast (%s) but status write lost CAS — row moved on",
                ait_tx_hash,
                refund_tx_hash,
            )
    except wdm._OPS_ERRORS as e:
        # #5067: an ops-class error before the intent persists is "not yet",
        # never terminal — writing 'failed' here stranded the row out of
        # every automatic pass (the resume pass needs an intent, the
        # rejected drive needs the 'rejected' status) although nothing was
        # signed and nothing moved. Leave the status exactly as it is: the
        # pass that owes the row re-selects it next poll — 'rejected' rows
        # through the rejected drive, over-cap rows through the
        # pending-release drain, 'failed' rows through the unrefunded-failed
        # drive, intent-carrying rows through the resume pass. The failure
        # count escalates a persistently failing row to the incident alert;
        # the per-pass error line stays the routine signal.
        logger.error("Failed to refund withdrawal %s: %s", ait_tx_hash, e)
        _record_refund_error_outcome(wdm, ait_tx_hash, e, expected_statuses)


async def _refund_one_rejected_row(row: dict[str, Any], head_height: int) -> str:
    """Proof-gate one intent-less 'rejected' row, then refund it (#5012/#5027).

    Returns 'refunded' only when the burn is proven WITHDRAW_SEAL_DEPTH-deep
    in the canonical chain and the refund invocation has run; otherwise the
    row keeps waiting. The gate is the same finality posture every release
    path honors (#1268/#1269): a canonical-confirmed burn, reseal bookkeeping
    on the canonical position, depth measured from it. A burn the chain no
    longer seals (or one still pooled) never earns the refund — the reorg
    un-burned the AIT and refunding would pay the user twice. The row is
    deliberately NOT transitioned to 'orphaned': the burn can re-seal at any
    later time, and only positive proof may ever release value.
    """
    from . import bridge_withdraw_monitor as wdm
    from .bridge_withdraw_shared import canonical_recheck_verdict

    ait_tx_hash = row["ait_tx_hash"]
    canonical = await wdm._fetch_withdraw_tx(ait_tx_hash)
    verdict, _orphan_reason = canonical_recheck_verdict(canonical)
    if verdict != "confirmed":
        return "still_waiting"
    canon_height = canonical.get("block_height") if canonical else None
    canon_hash = canonical.get("block_hash") if canonical else None
    if canon_height is None:
        return "still_waiting"
    if int(canon_height) != row["ait_block_height"] or (
        canon_hash and row["ait_block_hash"] and canon_hash != row["ait_block_hash"]
    ):
        # Same bookkeeping the awaiting-depth drain keeps: the depth wait
        # rides on the canonical seal, not the position the scan first saw.
        wdm.update_withdrawal_block(ait_tx_hash, int(canon_height), canon_hash)
    if head_height - int(canon_height) < wdm.WITHDRAW_SEAL_DEPTH:
        return "still_waiting"
    await wdm._refund_withdrawal(
        ait_tx_hash,
        row["from_address"],
        Decimal(str(row["amount_ait"])),
        row.get("error") or "rejected withdrawal refund",
        expected_statuses={"rejected"},
    )
    after = wdm.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if after and after["status"] == "refunded":
        return "refunded"
    return "still_waiting"


async def _resume_interrupted_refunds(head_height: int) -> dict[str, int]:
    """#5011: finish refunds whose intent persisted but whose completion
    write never landed. #5012/#5027: drive 'rejected' rows whose refund
    never started to exactly one proof-gated refund.

    The refund lane writes the signed envelope + hash onto the row BEFORE
    broadcast. A stop in the broadcast window — or a timeout after the
    node accepted — leaves the row in a pre-refund status carrying that
    intent. Every row here re-enters ``_refund_withdrawal``, which finishes
    exactly the recorded envelope (probe-adopt when the chain sealed it,
    byte-identical re-send otherwise) and never signs a second one; rows
    whose intent is legacy hash-only, rejected-dead, or unclassifiable are
    left for the operator's probe-driven refund-retry. Per-row containment:
    one failed row must not kill the pass for the rows behind it.

    The second part covers the complement: a 'rejected' row with NO intent
    was never inside the broadcast window at all (the decision is encoded
    in the row itself — a rejection above the dust floor is always owed
    its refund), so signing fresh is safe once the burn is proven deep in
    the canonical chain. Dust rows are deliberate write-offs and never
    enter the refund lane.
    """
    from . import bridge_withdraw_monitor as wdm

    resumed = {"finished": 0, "refunded": 0, "still_waiting": 0}
    for row in wdm.get_refund_interrupted_withdrawals():
        ait_tx_hash = row["ait_tx_hash"]
        try:
            await wdm._refund_withdrawal(
                ait_tx_hash,
                row["from_address"],
                Decimal(str(row["amount_ait"])),
                row.get("error") or "interrupted refund resumed",
                expected_statuses={row["status"]},
            )
            after = wdm.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
            if after and after["status"] == "refunded":
                resumed["finished"] += 1
            else:
                resumed["still_waiting"] += 1
        # containment: one failed row must not kill the pass — retried next poll
        except Exception as e:  # noqa: BLE001
            resumed["still_waiting"] += 1
            logger.error("Interrupted-refund resume failed for withdrawal %s: %s", ait_tx_hash, e)
    for row in wdm.get_unrefunded_failed_withdrawals():
        # #5067: 'failed' rows whose refund errored before anything was
        # signed. The 'failed' transition is itself the terminal-release
        # proof (the same proof the resume pass already relies on for
        # intent-carrying rows), so the row re-enters the refund lane
        # directly — no additional gate.
        try:
            await wdm._refund_withdrawal(
                row["ait_tx_hash"],
                row["from_address"],
                Decimal(str(row["amount_ait"])),
                row.get("error") or "failed withdrawal refund",
                expected_statuses={"failed"},
            )
            after = wdm.get_withdrawal_by_ait_tx_hash(row["ait_tx_hash"])
            if after and after["status"] == "refunded":
                resumed["refunded"] += 1
            else:
                resumed["still_waiting"] += 1
        # containment: one failed row must not kill the pass — retried next poll
        except Exception as e:  # noqa: BLE001
            resumed["still_waiting"] += 1
            logger.error("Unrefunded-failed refund drive failed for withdrawal %s: %s", row["ait_tx_hash"], e)
    for row in wdm.get_unrefunded_rejected_withdrawals():
        if Decimal(str(row["amount_ait"])) < wdm._REFUND_FEE_AIT:
            # deliberate write-off — refunding dust costs more than the refund
            continue
        try:
            resumed[await _refund_one_rejected_row(row, head_height)] += 1
        # containment: one failed row must not kill the pass — retried next poll
        except Exception as e:  # noqa: BLE001
            resumed["still_waiting"] += 1
            logger.error("Rejected-refund drive failed for withdrawal %s: %s", row["ait_tx_hash"], e)
    return resumed
