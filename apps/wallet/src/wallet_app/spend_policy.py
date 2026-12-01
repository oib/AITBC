"""Spend policy gate for wallet daemon signing (AGENT-SPEND-A-1 Phase A)."""

from __future__ import annotations

import os
from typing import Any

ALLOWED_OPS = frozenset({"wallet.execute", "escrow.fund", "transfer.approved"})


def spend_policy_enforced() -> bool:
    return os.getenv("AITBC_SPEND_POLICY_ENFORCE", "0").strip().lower() in ("1", "true", "yes")


def assert_transfer_allowed(amount: int, payload: dict[str, Any] | None) -> None:
    """Fail closed when enforcement is on: require payload with allowed op and max_amount.

    This is a **shape gate** for the daemon signing path only; spend caps are enforced
    on the coordinator via spend sessions (see docs/account-abstraction/security.md).
    """
    if not spend_policy_enforced():
        return
    if not payload:
        raise ValueError(
            "spend policy: transaction payload required (set op and max_amount); disable with AITBC_SPEND_POLICY_ENFORCE=0"
        )
    op = str(payload.get("op") or "wallet.execute")
    if op not in ALLOWED_OPS:
        raise ValueError(f"spend policy: disallowed op {op!r}")
    max_amount_raw = payload.get("max_amount")
    if max_amount_raw is None:
        raise ValueError("spend policy: max_amount required when enforcement is enabled")
    max_amount = _positive_int(max_amount_raw)
    if amount > max_amount:
        raise ValueError("spend policy: amount exceeds payload max_amount")


def _positive_int(raw: Any) -> int:
    """max_amount must be a positive integer (#3294).

    The old ``int(max_amount_raw)`` coercion silently weakened the cap:
    ``int(12.5)`` truncated to 12, ``int(True)`` became 1, and a malformed
    value raised TypeError — which escaped the send path's ValueError
    mapping as an HTTP 500. Digit strings stay accepted (JSON callers may
    quote the cap); floats, bools, non-positive and non-numeric values
    are refused with a clear policy error.
    """
    if isinstance(raw, bool):
        raise ValueError("spend policy: max_amount must be a positive integer")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValueError("spend policy: max_amount must be a positive integer")
    if value <= 0:
        raise ValueError("spend policy: max_amount must be a positive integer")
    return value
