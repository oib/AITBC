"""Automatic approval strategy - approves based on amount and island membership.

Moved from hermes_service.handlers.strategies.automatic_approval in v0.5.9 §3.
"""

import os
from decimal import InvalidOperation
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import ait_to_units, units_to_ait

from ..island_members import get_island_members
from .base_approval import ApprovalStrategy

logger = get_logger(__name__)

# 3 AIT in compute-units — the same grant size the hub pays on a first
# request (INITIAL_COIN_AMOUNT) and the default COIN_REQUEST_AUTO_APPROVE_MAX.
DEFAULT_AUTO_APPROVAL_AMOUNT = ait_to_units(3)


def _env_amount_units(name: str, default_units: int) -> int:
    """Read an env var holding an AIT amount and return compute-units.

    ``COIN_AUTOMATIC_APPROVAL_AMOUNT`` is an AIT amount (decimals allowed,
    e.g. ``3`` or ``2.5``) — the same convention as the sibling faucet knobs
    ``COIN_REQUEST_AUTO_APPROVE_MAX`` / ``_BUDGET_PER_HOUR`` / ``_PER_DAY``.
    The request ``amount`` the strategy compares against is in base units,
    so the threshold must be too. ``0`` disables automatic approval of
    repeat requests; a malformed value falls back to the default.
    """
    raw = os.getenv(name)
    if raw is None:
        return default_units
    try:
        units = ait_to_units(raw.strip())
    except (InvalidOperation, ValueError, OverflowError):
        logger.warning("%s=%r is not a decimal AIT amount; using %s units", name, raw, default_units)
        return default_units
    return max(units, 0)


class AutomaticApprovalStrategy(ApprovalStrategy):
    """Automatic approval strategy based on rules."""

    def __init__(self, coordinator_url: str, agent_id: str):
        super().__init__(coordinator_url, agent_id)
        self.max_auto_amount = _env_amount_units("COIN_AUTOMATIC_APPROVAL_AMOUNT", DEFAULT_AUTO_APPROVAL_AMOUNT)

    def approve(self, request: dict[str, Any]) -> dict[str, Any]:
        """
        Approve automatically if amount is under threshold and sender is island member.

        ``request["amount"]`` is in compute-units, matching
        ``self.max_auto_amount``.

        Returns:
            Dictionary with approval decision.
        """
        amount = request.get("amount", 0)
        sender = request.get("sender", "")

        # Check amount threshold
        if amount > self.max_auto_amount:
            reason = (
                f"Amount {units_to_ait(amount)} AIT exceeds auto-approval threshold {units_to_ait(self.max_auto_amount)} AIT"
            )
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

        # Check if sender is island member
        island_members = get_island_members()
        if sender not in island_members:
            reason = f"Sender {sender} is not a trusted island member"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

        # Auto-approve
        reason = (
            f"Auto-approved: amount {units_to_ait(amount)} AIT <= "
            f"{units_to_ait(self.max_auto_amount)} AIT and sender is island member"
        )
        self.log_decision(request, approved=True, reason=reason)

        return {
            "approved": True,
            "reason": reason,
            "signed_transaction": None,  # Will be generated later
        }
