"""AI approval strategy - uses Ollama to evaluate requests.

Moved from hermes_service.handlers.strategies.ai_approval in v0.5.9 §3.
"""

import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func

from aitbc.db import get_db_session
from aitbc.models import CoinRequest
from aitbc.utils.units import units_to_ait

from .base_approval import ApprovalStrategy


# Expected failure surface for the best-effort approval handlers below:
# filesystem/OS and transport errors, JSON/data-shape decode, lazy imports,
# outbound HTTP (httpx) and db-session errors. Genuine BaseExceptions still
# propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
    httpx.HTTPError,
)
try:
    from sqlalchemy.exc import SQLAlchemyError

    _OPS_ERRORS += (SQLAlchemyError,)
except ImportError:
    pass

# #3412: caller-controlled fields are untrusted prompt input. They must match
# their protocol shapes before they are allowed near the model at all —
# anything else is rejected without a model call.
_SENDER_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# The prompt demands "APPROVE: ..." or "REJECT: ..." on the first line. Anything
# else — including near-misses like "approved!" — fails closed.
_DECISION_RE = re.compile(r"^\s*(approve|reject)\s*:", re.IGNORECASE)


class AIApprovalStrategy(ApprovalStrategy):
    """AI approval strategy using Ollama nemotron-3-super:cloud model."""

    def __init__(self, coordinator_url: str, agent_id: str):
        super().__init__(coordinator_url, agent_id)
        self.ollama_url = os.getenv("OLLAMA_URL", "http://localhost:11434")
        self.model = os.getenv("OLLAMA_MODEL", "nemotron-3-super:cloud")
        self.enabled = os.getenv("ENABLE_AI_APPROVAL", "false").lower() == "true"

    def get_request_history(self, sender: str, days: int = 1) -> list[Any]:
        """Get request history for sender from last N days."""
        # CoinRequest columns are naive DateTime storing UTC — match the
        # column type so the comparison is tz-consistent (#1575).
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)

        with get_db_session() as session:
            requests = (
                session.query(CoinRequest)
                .filter(
                    CoinRequest.sender == sender,
                    # julianday(): created_at mixes ORM ' ' and legacy WS 'T'
                    # encodings under TEXT compare (#3403).
                    func.julianday(CoinRequest.created_at) >= func.julianday(cutoff),
                )
                .all()
            )

            return [
                {
                    "amount": r.amount,
                    "status": r.status.value if r.status is not None else None,
                    "created_at": r.created_at.isoformat() if r.created_at is not None else None,
                }
                for r in requests
            ]

    def approve(self, request: dict[str, Any]) -> dict[str, Any]:
        """
        Use AI to evaluate and approve/reject request.

        The model's answer is advisory only: field-shape validation, the
        automatic ceiling and strict output parsing are enforced here,
        independently of what the model says (#3412).

        Returns:
            Dictionary with AI approval decision.
        """
        if not self.enabled:
            reason = "AI approval is disabled"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

        sender = request.get("sender", "")
        amount = request.get("amount", 0)
        wallet_address = request.get("wallet_address", "")

        # Structured-field gate: sender/wallet are caller-controlled text —
        # they must match their protocol shapes or the request never reaches
        # the prompt (#3412 prompt-injection surface).
        if not isinstance(sender, str) or not _SENDER_RE.match(sender):
            reason = "sender is not a valid agent identifier"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}
        if not isinstance(wallet_address, str) or not _WALLET_RE.match(wallet_address):
            reason = "wallet_address is not a valid 0x address"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            reason = "amount must be a positive integer of compute-units"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

        # Hard cap independent of the model: the same automatic ceiling the
        # WS handler applies — an APPROVE verdict can never exceed it.
        from ..coin_request_policy import auto_approve_ceiling

        ceiling = auto_approve_ceiling()
        if amount > ceiling:
            reason = f"Amount {units_to_ait(amount)} AIT exceeds the automatic approval ceiling"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

        # Get request history
        history = self.get_request_history(sender, days=1)

        # Build prompt for AI — amounts are labelled in AIT, never raw units.
        prompt = self._build_prompt(sender, amount, wallet_address, history)

        try:
            # Query Ollama (sync client because approve is a sync method;
            # callers on the event loop must run this via asyncio.to_thread)
            with httpx.Client(timeout=30) as client:
                response = client.post(
                    f"{self.ollama_url}/api/generate",
                    json={"model": self.model, "prompt": prompt, "stream": False},
                )

            if response.status_code != 200:
                reason = f"Ollama API error: {response.status_code}"
                self.log_decision(request, approved=False, reason=reason)
                return {"approved": False, "reason": reason, "signed_transaction": None}

            result = response.json()
            ai_response = str(result.get("response", "")).strip()

            # Strict parse: only a first-line "APPROVE:" / "REJECT:" verdict
            # counts; anything else fails closed (#3412).
            match = _DECISION_RE.match(ai_response.splitlines()[0] if ai_response else "")
            if match is None:
                reason = "AI returned an unparseable decision"
                self.log_decision(request, approved=False, reason=reason)
                return {"approved": False, "reason": reason, "signed_transaction": None}
            approved = match.group(1).lower() == "approve"
            reason = f"AI decision: {ai_response}"

            self.log_decision(request, approved=approved, reason=reason)

            return {"approved": approved, "reason": reason, "signed_transaction": None}

        except _OPS_ERRORS as e:
            reason = f"AI approval error: {str(e)}"
            self.log_decision(request, approved=False, reason=reason)
            return {"approved": False, "reason": reason, "signed_transaction": None}

    def _build_prompt(self, sender: str, amount: int, wallet_address: str, history: list[Any]) -> str:
        """Build prompt for AI evaluation. Amounts are shown in AIT."""
        history_text = (
            "\n".join([f"- {units_to_ait(h['amount'])} AIT, status: {h['status']}, at {h['created_at']}" for h in history])
            if history
            else "No recent requests"
        )

        prompt = f"""You are an AI assistant for approving coin transfer requests in a blockchain network.

Current request:
- Sender: {sender}
- Amount: {units_to_ait(amount)} AIT
- Wallet address: {wallet_address}

Request history (last 1 day):
{history_text}

Evaluate this request and respond with either "APPROVE" or "REJECT" followed by a brief reason.
Consider factors like:
- Request amount
- Sender's request history
- Pattern of requests

Response format: "APPROVE: [reason]" or "REJECT: [reason]" """

        return prompt
