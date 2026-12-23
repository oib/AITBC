"""Database schema for coin requests.

Moved from hermes_service.storage.schema in v0.5.9 §1
to provide a shared model for both the Agent Coordinator and CLI.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import declarative_base

Base: Any = declarative_base()


class CoinRequestStatus(StrEnum):
    """Status of a coin request."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    # Written by the WS coin path when a signed payout fails after the claim
    # marker lands (#3410) — without this member every ORM load of such a row
    # raises LookupError.
    FAILED = "failed"


class CoinRequest(Base):
    """Coin request model for database storage."""

    __tablename__ = "coin_requests"

    id = Column(String, primary_key=True)
    sender = Column(String, nullable=False, index=True)
    recipient = Column(String, nullable=False)
    amount = Column(Integer, nullable=False)
    wallet_address = Column(String, nullable=False)
    status = Column(SQLEnum(CoinRequestStatus), default=CoinRequestStatus.PENDING, nullable=False, index=True)
    approval_mode = Column(String, nullable=False)
    approved_by = Column(String, nullable=True)
    approved_at = Column(DateTime, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    # Naive-UTC on purpose: agent-coordinator strips tzinfo at write time and
    # the expiry queries rely on naive string ordering — do not switch to an
    # aware default. datetime.utcnow() is deprecated; this lambda stores the
    # identical value without the DeprecationWarning.
    created_at = Column(DateTime, default=lambda: datetime.now(UTC).replace(tzinfo=None), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    # Written once, at the moment the payment claim first lands — the rolling
    # auto-grant budget windows count payments by THIS time, not by the
    # registration time (#5170: rows registered early and executed late used
    # to fall out of the window before they were paid). NULL for rows nobody
    # has begun paying; pre-#5170 paid rows read as their created_at through
    # the window SQL's COALESCE fallback.
    executed_at = Column(DateTime, nullable=True)
    # #5171: 1 when the row was written with proof that the caller is the
    # agent it names — an authenticated /register whose sender and wallet
    # match the principal, or the server-side first-grant write for an
    # authenticated agent. NULL/0 rows count only for their exact
    # (sender, wallet) pair in the prior-grant probe; proven rows keep the
    # strong sender-or-wallet attribution the grant ceiling needs.
    sender_proven = Column(Integer, nullable=True)
    signed_transaction = Column(Text, nullable=True)
    transaction_hash = Column(String, nullable=True, index=True)
    audit_log = Column(Text, nullable=True)
