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
        return max(sealed, max(pending) + 1)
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
) -> str:
    """Submit the refund transaction returning AIT to the user.

    ``on_intent`` (#3330) is invoked with the deterministic tx hash after
    each signing attempt and before the POST — the caller persists it so a
    timeout-after-acceptance or a post-submit crash still leaves the
    envelope hash on the row. Returning False aborts the broadcast: the
    row moved on and paying it would double-refund."""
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
        "payload": {"amount": value, "reason": "bridge_withdrawal_failed"},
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
                if not on_intent(wdm._compute_tx_hash(tx_payload)):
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
            if chain_probe is not None:
                found = await chain_probe()
                if found:
                    if wdm.update_withdrawal_status(
                        ait_tx_hash, "refunded", refund_tx_hash=found, error=reason, expected_statuses=expected_statuses
                    ):
                        logger.info("Adopted existing refund %s for withdrawal %s", found, ait_tx_hash)
                    else:
                        logger.warning(
                            "Withdrawal %s refund adoption (%s) lost CAS — row moved on",
                            ait_tx_hash,
                            found,
                        )
                    return
            # The row keeps its current status; only refund_tx_hash lands.
            # Every caller passes a single-element expected_statuses set.
            park_status = next(iter(expected_statuses), "failed") if expected_statuses else "failed"

            def _persist_refund_intent(tx_hash: str) -> bool:
                return wdm.update_withdrawal_status(
                    ait_tx_hash,
                    park_status,
                    refund_tx_hash=tx_hash,
                    expected_statuses=expected_statuses,
                )

            refund_tx_hash = await wdm._submit_bridge_refund(user, gross_ait, on_intent=_persist_refund_intent)
        if wdm.update_withdrawal_status(
            ait_tx_hash, "refunded", refund_tx_hash=refund_tx_hash, error=reason, expected_statuses=expected_statuses
        ):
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
        logger.error("Failed to refund withdrawal %s: %s", ait_tx_hash, e)
        if not wdm.update_withdrawal_status(
            ait_tx_hash, "failed", error=f"refund failed: {e}", expected_statuses=expected_statuses
        ):
            logger.warning("Withdrawal %s 'failed' write lost CAS — row moved on", ait_tx_hash)
