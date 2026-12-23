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
"""

from __future__ import annotations

from decimal import Decimal

from aitbc.aitbc_logging import get_logger
from wallet_app.utc_time import parse_stored

from .bridge_db import (
    get_exchange_eth_tx_hashes,
    get_other_eth_tx_hashes,
    get_sell_eth_tx_hashes,
    get_withdrawal_by_ait_tx_hash,
)
from .bridge_float_reserve import ReserveUnknownError
from .bridge_withdraw_shared import _OPS_ERRORS, scan_first_release_evidence

logger = get_logger(__name__)


class ReserveHeldError(RuntimeError):
    """#5092: the first-release restore scan held the row — pre-flight,
    nothing signed; the caller's exception surface treats it like the
    reserve gates (the row is already parked needs_review)."""


async def _first_release_restore_gate(ait_tx_hash: str, eth_address: str, amount_eth: Decimal) -> None:
    """#5092: chain truth before any automatic first release — a restored
    ledger row carries no intent, so the absence of one proves nothing.
    Scans the ETH chain for a sealed payment of exactly this recipient+
    amount since the row's own creation. Recipient+amount evidence is
    HOLD-only (never adoption-proof): a match or an unreachable horizon
    parks the row 'needs_review' with a critical restore-suspect alert;
    an inconclusive scan raises ReserveUnknownError — the transient-read
    fault shape the drain already retries honestly. Rows with a recorded
    intent and operator re-releases never reach here.
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor (#3803 pattern)

    row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    created = parse_stored(str(row.get("created_at") or "")) if row else None
    if created is None:
        # No trustworthy horizon — the scan cannot bound itself; never sign.
        await wdm._update_status_with_retry(
            ait_tx_hash,
            "needs_review",
            error="first-release restore scan has no created_at horizon — held for operator reconciliation",
            expected_statuses=None,
        )
        logger.critical(
            "ALERT: withdrawal %s held — no created_at horizon for the restore scan; reconcile per the restore runbook",
            ait_tx_hash,
        )
        raise ReserveHeldError(f"withdrawal {ait_tx_hash} held for review — no scan horizon")
    exclude = frozenset(h.lower() for h in _first_release_exclusion_set(ait_tx_hash))
    amount_wei = int(amount_eth * Decimal(10**18))
    try:
        head = int(await wdm._eth_rpc("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            wdm._eth_rpc,
            wallet=str(wdm.ETH_WALLET_ADDRESS or ""),
            dest=str(eth_address),
            amount_wei=amount_wei,
            # generous clock-skew margin — a payment can never precede the row,
            # so this only costs false-positive margin, never coverage
            since_ts=int(created.timestamp()) - 3600,
            exclude=exclude,
            head=head,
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
        "needs_review",
        error=(
            f"first-release restore scan verdict {scan['verdict']}"
            + (
                f" — sealed payment {scan.get('tx_hash')} to {eth_address} already exists"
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
