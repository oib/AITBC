"""#5055: reconcile step for DISBURSING grant milestones.

The disburse request reserves the milestone and submits the treasury
TRANSFER, but the wait is bounded — a payout that does not seal in time
answers 504 and stays DISBURSING. Before this reconciler nothing ever
looked at it again: no finish when the transfer sealed late, no release
when it provably never landed, so the milestone could neither complete
nor be retried and the grant's reserved headroom stayed locked behind it.

One pass per sweep, per DISBURSING milestone:

- ``sealed`` — the transfer is on-chain: complete the disburse exactly as
  the request path would have (milestone PAID, reservation converts to
  ``disbursed_amount``). The money already moved; this is the accounting
  catching up to it.
- ``absent`` — chain and mempool probes both answered cleanly with no
  match: the submit provably never landed, so the reservation is released
  to APPROVED and the milestone can be disbursed again.
- ``pending``/``unknown`` — the transfer may still move or absence cannot
  be proven: the reservation stays. Releasing on unproven absence is how
  double-payments happen.

The reconcile probe reuses ``GrantPayoutService.reconcile_ambiguous_submit``
— the same payload-matching scan the #4382 inline path uses, deliberately
conservative about what "absent" means.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from typing import Any

from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger

from ....storage.db import get_engine
from ..domain.grant import GrantMilestone, MilestoneStatus
from .grant_payout import GrantPayoutService
from .grant_service import GrantService

logger = get_logger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def reconciler_enabled() -> bool:
    """The reconciler only completes or releases reservations — it never
    submits — so it is safe by default; operators may still opt out."""
    return os.getenv("GRANT_DISBURSING_RECONCILER_ENABLED", "true").lower() in {"1", "true", "yes"}


def _derive_grantee_wallet(session: Session, developer_id: str) -> str | None:
    """Resolve the payout wallet for a grant's applicant — the same walk the
    disburse route performs (developer row first, then users -> wallets ->
    developer for wallet-login subjects)."""
    from sqlmodel import col

    from ....contexts.developer.domain.developer import Developer

    developer = session.get(Developer, developer_id)
    if developer is not None and developer.wallet_address:
        return str(developer.wallet_address)
    from ....contexts.infrastructure.domain.user import Wallet

    try:
        addresses = session.execute(select(Wallet.address).where(col(Wallet.user_id) == developer_id)).scalars().all()
    except Exception:  # noqa: BLE001
        # a missing identity schema must not kill the sweep
        return None
    return str(addresses[0]) if addresses else None


def _evidence_payout(milestone: GrantMilestone) -> dict[str, Any]:
    evidence = milestone.evidence if isinstance(milestone.evidence, dict) else {}
    payout = evidence.get("disbursement")
    return payout if isinstance(payout, dict) else {}


def min_age_seconds() -> int:
    """#5203: the sweep leaves milestones alone until they are clearly older
    than a request can run. The disburse request reserves first and sends
    the transfer afterwards — a sweep in between provably finds nothing, and
    releasing there is the audit's double payment exactly. The sealing wait
    is 45s with block times well above it; triple it for submit overhead."""
    return _env_int("GRANT_DISBURSING_MIN_AGE_SECONDS", 180)


async def reconcile_one(session: Session, payout: Any, milestone: GrantMilestone) -> str:
    """Reconcile a single DISBURSING milestone. Returns the outcome key."""
    from datetime import UTC, datetime

    updated = milestone.updated_at
    if updated is not None:
        if updated.tzinfo is not None:
            updated = updated.astimezone(UTC).replace(tzinfo=None)
        age = (datetime.now(UTC).replace(tzinfo=None) - updated).total_seconds()
        if age < min_age_seconds():
            return "held"
    service = GrantService(session)
    recorded = _evidence_payout(milestone)
    recipient = recorded.get("recipient")
    if not recipient:
        # Pre-#5055 rows and crash-interrupted attempts may carry no intent.
        # The grantee's registered wallet is what the request path would have
        # used — the same fallback the scan needs, never a silent skip.
        grant = service.get_grant(milestone.grant_id)
        if grant is not None:
            recipient = _derive_grantee_wallet(session, grant.developer_id)
    if not recipient:
        logger.error(
            "DISBURSING milestone %s carries no recipient and none can be derived — needs operator reconciliation",
            milestone.id,
        )
        return "unreconcilable"
    try:
        amount = Decimal(str(recorded.get("amount_ait") or milestone.amount))
    except Exception:  # noqa: BLE001
        # a corrupt amount must not kill the sweep
        logger.error("DISBURSING milestone %s carries an unreadable amount — skipping", milestone.id)
        return "unreconcilable"

    state, found_hash = await payout.reconcile_ambiguous_submit(
        to_address=recipient,
        amount_ait=amount,
        milestone_id=milestone.id,
    )
    if state == "sealed":
        tx_hash = found_hash or recorded.get("tx_hash") or ""
        payout_meta = {
            "treasury": recorded.get("treasury", ""),
            "recipient": recipient,
            "amount_ait": str(amount),
        }
        service.complete_milestone_disburse(milestone.grant_id, milestone.id, tx_hash=tx_hash, payout=payout_meta)
        logger.info("reconciler: milestone %s payout sealed — completed as PAID (%s)", milestone.id, tx_hash)
        return "completed"
    if state == "absent":
        service.release_milestone_payout(milestone.grant_id, milestone.id)
        logger.info("reconciler: milestone %s payout provably never landed — reservation released to APPROVED", milestone.id)
        return "released"
    return "held"


async def reconcile_disbursing_once(session: Session, payout: Any) -> dict[str, int]:
    """One reconcile pass over every DISBURSING milestone."""
    counts = {"seen": 0, "completed": 0, "released": 0, "held": 0, "unreconcilable": 0, "failed": 0}
    milestone_ids = list(
        session.execute(select(GrantMilestone.id).where(GrantMilestone.status == MilestoneStatus.DISBURSING)).scalars().all()
    )
    for milestone_id in milestone_ids:
        counts["seen"] += 1
        milestone = session.get(GrantMilestone, milestone_id)
        if milestone is None or milestone.status != MilestoneStatus.DISBURSING:
            continue
        try:
            outcome = await reconcile_one(session, payout, milestone)
        except Exception as e:  # noqa: BLE001
            # one bad row must not stop the sweep
            counts["failed"] += 1
            logger.error("reconciler: milestone %s reconcile raised: %s", milestone_id, e)
            session.rollback()  # ratchet: unawaited-async — sqlmodel Session.rollback is sync
            continue
        counts[outcome] += 1
    return counts


class GrantDisbursingReconciler:
    """Sweeper wrapper — same shape as the other coordinator sweepers."""

    def __init__(self, interval_seconds: int | None = None, session_factory: Any = None) -> None:
        self.interval_seconds = interval_seconds or _env_int("GRANT_DISBURSING_RECONCILE_INTERVAL_SECONDS", 120)
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    async def run_once(self) -> dict[str, int]:
        payout = GrantPayoutService()
        with self._session_factory() as session:
            return await reconcile_disbursing_once(session, payout)

    async def run_forever(self) -> None:
        logger.info("Grant DISBURSING reconciler started: interval=%ss", self.interval_seconds)
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error("Grant DISBURSING reconcile pass failed: %s", e)
                continue
            if counts["completed"] or counts["released"] or counts["failed"] or counts["unreconcilable"]:
                logger.info("Grant DISBURSING reconcile: %s", counts)


__all__ = ["GrantDisbursingReconciler", "reconcile_disbursing_once", "reconciler_enabled"]
