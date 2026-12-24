"""#5092: first-release restore scan gate — chain truth before any automatic
first ETH release.

A restored ledger row carries no release intent, so the absence of one
proves nothing: the original timeline's payment may already be sealed on
the ETH chain. Before any automatic first release signs, this gate scans
the chain for a receipt-verified payment of exactly the row's recipient+
amount since the row's own creation horizon. Recipient+amount evidence is
HOLD-only, never adoption-proof (the auditor's direction — a coincidental
same-shape payment can never be distinguished from this row's). Matches
and unreachable horizons park the row needs_review; an inconclusive scan
is the transient-read-fault shape the drains already retry.

The scan primitive itself lives in ``bridge_withdraw_shared``; this module
carries the lane-integration half — ledger reads, horizon derivation, the
exclusion set, and the verdict-to-ledger mapping.

Held rows park at each lane's machine-terminal operator-gated status
(``needs_review_release`` withdraw / ``needs_review_sweep`` sell+exchange),
never plain ``needs_review``: the lanes' resume passes treat plain
needs_review as a transient verification state and resolve intent-less rows
as never-broadcast — refunding on top of the original timeline's sealed
payment, the exact compound-loss shape this gate exists to prevent.
"""

from __future__ import annotations

from decimal import Decimal

from aitbc.aitbc_logging import get_logger
from wallet_app.utc_time import parse_block_time

from .bridge_db import (
    get_exchange_eth_tx_hashes,
    get_other_eth_tx_hashes,
    get_sell_eth_tx_hashes,
    get_withdrawal_by_ait_tx_hash,
)
from .bridge_float_reserve import ReserveUnknownError
from .bridge_withdraw_shared import _OPS_ERRORS, release_scan_covered_by_approval, scan_first_release_evidence

logger = get_logger(__name__)


class ReserveHeldError(RuntimeError):
    """#5092: the first-release restore scan held the row — pre-flight,
    nothing signed; the caller's exception surface treats it like the
    reserve gates (the row is already parked needs_review)."""


async def _first_release_restore_gate(ait_tx_hash: str, eth_address: str, amount_eth: Decimal) -> None:
    """#5092: chain truth before any automatic first release — a restored
    ledger row carries no intent, so the absence of one proves nothing.
    Scans the ETH chain for a sealed payment to this recipient at ANY
    amount (#5200 — the row is re-priced at release time, exact-amount
    evidence is evaded by price movement) since the withdrawal burn's
    chain-seal time, never the row's creation. Recipient evidence is
    HOLD-only (never adoption-proof): a match or an unreachable horizon
    parks the row 'needs_review' with a critical restore-suspect alert;
    an inconclusive scan raises ReserveUnknownError — the transient-read
    fault shape the drain already retries honestly. Rows with a recorded
    intent and operator re-releases never reach here.
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor (#3803 pattern)

    row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    # #5200: the horizon is the burn's chain-seal time, never the row's
    # created_at — a restored row is created NOW, so a creation-anchored
    # scan is blind to any payment older than an hour although the payment
    # can never precede the withdrawal's burn. The burn block carries the
    # AIT chain's own timestamp; the margin covers cross-chain clock skew
    # generously (cost only, never coverage). A row whose burn time is
    # unreadable scans to the bottom of the reachable chain — cap_hit
    # holds exactly as a match does, the conservative shape.
    # One burn fetch feeds both scan inputs (#5200's horizon and #5202's era
    # input — the cherry-pick duplication the c901 ratchet caught). The burn's
    # chain-seal time is the horizon because a payment can never precede the
    # withdrawal's burn, and the era input because a re-created row's created_at
    # is this instance's write time even when the sale sealed pre-restore.
    # Parse with parse_block_time (#5226 — a block timestamp is UTC even
    # zoneless).
    # #5267: an unreadable burn block is the transient-read-fault shape, never
    # a reason to scan without the horizon. The scan-deep fallback this
    # replaced degenerated in practice: capped at the scan limit it ended as
    # cap_hit every time, and cap_hit parks a brand-new row machine-terminal
    # over one dropped read — the exact "one short outage leaves work for a
    # person" shape the sell lane never had (its lock-read failure raises into
    # the same ReserveUnknownError the drains already retry). Nothing is paid
    # until the horizon is known; a row whose reads recover releases on the
    # next pass without operator action.
    since_ts = 0
    sale_seal_ts: float | None = None
    burn_height = row.get("ait_block_height") if row else None
    if burn_height is not None:
        from .sell_escrow_settlement import _fetch_block_by_height

        try:
            burn_block = await _fetch_block_by_height(int(burn_height))
        # broad catch deliberate — any read failure is the transient shape
        except Exception as exc:  # noqa: BLE001
            raise ReserveUnknownError(
                f"burn block {burn_height} unreadable for {ait_tx_hash}: {exc} — the scan horizon is unknown; retried next pass"
            ) from exc
        if not burn_block:
            raise ReserveUnknownError(
                f"burn block {burn_height} not found for {ait_tx_hash} — the scan horizon is unknown; retried next pass"
            )
        try:
            burn_epoch = parse_block_time(str(burn_block.get("timestamp") or "")).timestamp()
        except (TypeError, ValueError) as exc:
            raise ReserveUnknownError(
                f"burn block {burn_height} has no readable timestamp for {ait_tx_hash}: {exc} — the scan horizon is unknown; retried next pass"
            ) from exc
        since_ts = max(0, int(burn_epoch) - 3600)
        sale_seal_ts = burn_epoch
    exclude = frozenset(h.lower() for h in _first_release_exclusion_set(ait_tx_hash))
    try:
        head = int(await wdm._eth_rpc("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            wdm._eth_rpc,
            wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
            dest=str(eth_address),
            # #5200: None — any amount to this recipient is hold evidence.
            # The withdrawal is re-priced at release time, so the original
            # payment's amount is whatever the price was then; every
            # legitimate same-recipient payment is in the exclusion set.
            amount_wei=None,
            since_ts=since_ts,
            exclude=exclude,
            head=head,
            sale_seal_ts=sale_seal_ts,
        )
    except _OPS_ERRORS as exc:
        # an inconclusive scan proves nothing either way — the transient
        # read-fault shape the drains already retry honestly; never sign.
        raise ReserveUnknownError(f"first-release restore scan unreachable for {ait_tx_hash}: {exc}") from exc
    if scan["verdict"] == "clean":
        return
    if scan["verdict"] == "inconclusive":
        raise ReserveUnknownError(f"first-release restore scan inconclusive for {ait_tx_hash}: {scan.get('detail')}")
    # match or cap_hit — both are hold-shaped: the value may already have
    # moved, or the row is too old for the automatic lane to prove otherwise.
    await wdm._update_status_with_retry(
        ait_tx_hash,
        "needs_review_release",
        error=(
            f"first-release restore scan verdict {scan['verdict']}"
            + (
                f" — sealed payment {scan.get('tx_hash')} to {eth_address} already exists ({scan.get('detail')})"
                if scan["verdict"] == "match"
                else ""
            )
            + "; held for operator reconciliation"
        ),
        expected_statuses=None,
    )
    logger.critical(
        "ALERT: withdrawal %s first release held — restore scan verdict %s (%s); reconcile per the restore runbook",
        ait_tx_hash,
        scan["verdict"],
        scan.get("detail"),
    )
    raise ReserveHeldError(f"withdrawal {ait_tx_hash} held for review — restore scan verdict {scan['verdict']}")


def _first_release_exclusion_set(ait_tx_hash: str) -> set[str]:
    """#5092/#5022: every ETH payment hash the ledger already attributes —
    other withdrawals' releases, sell-lane payouts, exchange payouts. An
    attributed payment is explained, never evidence against this row."""
    out: set[str] = set(get_other_eth_tx_hashes(ait_tx_hash))
    out |= set(get_sell_eth_tx_hashes())
    out |= set(get_exchange_eth_tx_hashes())
    return out


def _sell_lock_status_write(ait_tx_hash: str, status: str, **fields) -> bool:
    """Deferred delegate to ``sell_escrow_monitor.update_sell_lock_status`` —
    the sell harness patches its flaky-write stubs onto that module, so the
    write must read the attribute at call time (the settlement lane's own
    pattern)."""
    from . import sell_escrow_monitor as _sem

    return _sem.update_sell_lock_status(ait_tx_hash, status, **fields)


async def _sell_first_release_restore_gate(row: dict, amount_eth: Decimal) -> None:
    """#5092 case 2: chain truth before any automatic first ETH release of
    a sell lock. The auditor's direction verbatim: look for an outgoing
    transfer of the bridge wallet to the same recipient with the same
    amount since the lock, and hold on a match. The horizon is the lock's
    own chain height — the row carries ``locked_height`` even when the
    ledger was restored around it, because the monitor re-reads it off the
    chain tx. Recipient+amount evidence is HOLD-only (never adoption-proof);
    the pricing-drift caveat is deliberate: a recomputed amount that no
    longer matches the original payment misses, which the auditor accepted
    — the window is heuristic evidence, not proof.
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor (#3803 pattern)

    ait_tx_hash = str(row["ait_tx_hash"])
    eth_address = str(row.get("shop_eth_address") or "")
    locked_height = row.get("locked_height")
    if locked_height is None:
        # #5243: a row the scan can never evaluate has no scan-based protection
        # either way — the operator's attestation is the designed exit (the
        # approval exists precisely because the row was scan-held; without
        # coverage resume-release could never release it). The temporal
        # binding is moot here: no evidence can ever be produced.
        if str(row.get("first_release_scan") or "") == "operator_cleared":
            return
        _sell_lock_status_write(
            ait_tx_hash,
            "needs_review_sweep",
            first_release_scan="no_horizon",
            error="first-release restore scan has no locked_height horizon — held for operator reconciliation",
        )
        logger.critical(
            "ALERT: sell lock %s held — no locked_height horizon for the restore scan; reconcile per the restore runbook",
            ait_tx_hash,
        )
        raise ReserveHeldError(f"sell lock {ait_tx_hash} held for review — no scan horizon")
    amount_wei = int(amount_eth * Decimal(10**18))
    try:
        # the horizon is the lock's own chain time: locked_height is an
        # AIT-chain height (the escrow lock is an AIT-chain tx), so the
        # timestamp comes from the AIT chain's block — wall-clock time is
        # the shared reference across the two chains. The local row's
        # locked_at is the observation time, useless post-restore.
        from .sell_escrow_settlement import _fetch_block_by_height

        lock_block = await _fetch_block_by_height(int(locked_height))
        if not lock_block:
            raise RuntimeError(f"lock block {locked_height} unreadable")
        lock_ts_raw = lock_block.get("timestamp")
        lock_dt = parse_block_time(str(lock_ts_raw)) if lock_ts_raw else None
        if lock_dt is None:
            raise RuntimeError(f"lock block {locked_height} has no readable timestamp")
        lock_ts = int(lock_dt.timestamp())
        head = int(await wdm._eth_rpc("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            wdm._eth_rpc,
            wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
            dest=eth_address,
            amount_wei=amount_wei,
            # since the lock, with the same generous clock margin — a payment
            # can never precede the lock it pays for
            since_ts=lock_ts - 3600,
            exclude=frozenset(h.lower() for h in _first_release_exclusion_set(ait_tx_hash)),
            head=head,
            sale_seal_ts=float(lock_ts),
        )
    except _OPS_ERRORS as exc:
        # inconclusive proves nothing either way — the transient-read-fault
        # shape the lane already retries honestly; never sign.
        raise ReserveUnknownError(f"first-release restore scan unreachable for sell lock {ait_tx_hash}: {exc}") from exc
    if scan["verdict"] == "clean":
        return
    if scan["verdict"] == "inconclusive":
        raise ReserveUnknownError(f"first-release restore scan inconclusive for sell lock {ait_tx_hash}: {scan.get('detail')}")
    # match or cap_hit — both hold-shaped. #5243: the operator's
    # attestation no longer switches the scan off — it covers exactly the
    # evidence the operator could have looked at. cap_hit is the pure
    # uncertainty the attestation exists for; match evidence is covered
    # only when it sealed strictly before the attestation. Evidence sealed
    # after — the restored-backup shape, a payment the operator never saw —
    # holds exactly as if unapproved.
    if release_scan_covered_by_approval(row, scan):
        return
    _sell_lock_status_write(
        ait_tx_hash,
        "needs_review_sweep",
        # #5198: the verdict rides in a machine-readable column — the
        # operator surface (refund refusals, resume/record exits) reads
        # evidence, not prose. Pre-#5198 rows carry the prose only; the
        # readers fall back to the error-text prefix.
        first_release_scan="match" if scan["verdict"] == "match" else "cap_hit",
        error=(
            f"first-release restore scan verdict {scan['verdict']}"
            + (
                f" — sealed payment {scan.get('tx_hash')} to {eth_address} already exists ({scan.get('detail')})"
                if scan["verdict"] == "match"
                else ""
            )
            + "; held for operator reconciliation"
        ),
    )
    logger.critical(
        "ALERT: sell lock %s first release held — restore scan verdict %s (%s); reconcile per the restore runbook",
        ait_tx_hash,
        scan["verdict"],
        scan.get("detail"),
    )
    raise ReserveHeldError(f"sell lock {ait_tx_hash} held for review — restore scan verdict {scan['verdict']}")


async def _exchange_first_release_restore_gate(row: dict, seller_eth: str, amount_eth: Decimal) -> None:
    """#5092 case 4 (ETH half): chain truth before any automatic first ETH
    release of an exchange settlement. Same shape as the sell lane: a
    restored ledger re-creates the settlement row without an intent, so
    nothing local proves the original timeline's payment to the seller.
    The horizon is the inbound lock's own chain time — the row's
    ``lock_tx_hash`` anchor (#2888) survives the restore because the lane
    re-reads it off the chain trade; the lock's block timestamp comes from
    the AIT chain. Recipient+amount evidence is HOLD-only, never adopt;
    scan failures are the transient-reserve shape the lane retries.
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor (#3803 pattern)
    from . import sell_escrow_monitor as sellmon  # chain-generic AIT-chain reads

    row_id = str(row["id"])
    lock_tx_hash = row.get("lock_tx_hash")
    amount_wei = int(amount_eth * Decimal(10**18))

    async def _hold(reason: str, scan_verdict: str) -> None:
        from .exchange_settlement_driver import _update_with_retry

        # #5198: machine-readable verdict column, same shape as the sell lane.
        await _update_with_retry(
            row_id, "needs_review_sweep", error=reason, first_release_scan=scan_verdict, expected_statuses=None
        )
        logger.critical(
            "ALERT: exchange settlement %s first release held — %s; reconcile per the restore runbook",
            row_id,
            reason,
        )
        raise ReserveHeldError(f"exchange settlement {row_id} held for review — {reason}")

    if not lock_tx_hash:
        # #5243: same structural shape as the sell lane — the scan can never
        # run without the horizon anchor, so the attestation is the exit.
        if str(row.get("first_release_scan") or "") == "operator_cleared":
            return
        await _hold("first-release restore scan has no lock_tx_hash horizon — held for operator reconciliation", "no_horizon")
    try:
        lock_tx = await sellmon._fetch_tx_by_hash(str(lock_tx_hash))
        if not lock_tx or lock_tx.get("block_height") is None:
            raise RuntimeError(f"lock tx {lock_tx_hash} unreadable or unsealed")
        lock_block = await sellmon._fetch_block_by_height(int(lock_tx["block_height"]))
        if not lock_block:
            raise RuntimeError(f"lock block {lock_tx['block_height']} unreadable")
        lock_dt = parse_block_time(str(lock_block.get("timestamp") or ""))
        lock_ts = int(lock_dt.timestamp())
        head = int(await wdm._eth_rpc("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            wdm._eth_rpc,
            wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
            dest=str(seller_eth),
            amount_wei=amount_wei,
            # since the inbound lock, generous clock margin — the payment
            # can never precede the lock the trade is built on
            since_ts=lock_ts - 3600,
            exclude=frozenset(h.lower() for h in _first_release_exclusion_set("")),
            head=head,
            sale_seal_ts=float(lock_ts),
        )
    except _OPS_ERRORS as exc:
        # inconclusive proves nothing either way — the transient-read-fault
        # shape the lane already retries honestly; never sign.
        raise ReserveUnknownError(f"first-release restore scan unreachable for settlement {row_id}: {exc}") from exc
    if scan["verdict"] == "clean":
        return
    if scan["verdict"] == "inconclusive":
        raise ReserveUnknownError(f"first-release restore scan inconclusive for settlement {row_id}: {scan.get('detail')}")
    # match or cap_hit — both hold-shaped. #5243: same coverage contract as
    # the sell lane — the attestation covers cap_hit uncertainty and
    # pre-attestation evidence, never a payment sealed after it.
    if release_scan_covered_by_approval(row, scan):
        return
    await _hold(
        f"first-release restore scan verdict {scan['verdict']}"
        + (f" — sealed payment {scan.get('tx_hash')} to {seller_eth} already exists" if scan["verdict"] == "match" else "")
        + "; held for operator reconciliation",
        "match" if scan["verdict"] == "match" else "cap_hit",
    )
