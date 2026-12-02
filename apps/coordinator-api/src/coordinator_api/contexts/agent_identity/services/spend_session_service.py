"""Spend session lifecycle (AGENT-SPEND-A-1 Phase A)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import delete, desc, update
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger

from ..domain.agent_identity import AgentSpendSession, WalletAuditLog
from ..domain.spend_policy import ALLOWED_PERMISSIONS, SpendSessionCapError

logger = get_logger(__name__)

# #3882: bound the two unbounded surfaces in this service.
# ``list_sessions`` returned every row per agent; cap the page at the most
# recent sessions (response stays a plain list — callers page by recency).
_MAX_LISTED_SESSIONS = 200
# ``_audit`` appends a permanent WalletAuditLog row per session op with no
# retention anywhere. Count-based prune-on-write: after each audit insert,
# delete the agent's rows beyond the newest _MAX_AUDIT_ROWS_PER_AGENT.
# Count-based (not age-based) because audit value concentrates in recent
# ops and a quiet agent's old rows cost nothing until it acts again.
_MAX_AUDIT_ROWS_PER_AGENT = 500


def _validate_cap_ait(cap_ait: Decimal) -> None:
    if not cap_ait.is_finite() or cap_ait <= 0:
        raise ValueError("cap_ait must be a finite value greater than zero")


def _validate_expires_at(expires_at: datetime | None) -> None:
    if expires_at is None:
        return
    if expires_at.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware")
    if expires_at <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")


def _as_aware_utc(dt: datetime) -> datetime:
    """Return ``dt`` as an aware UTC datetime.

    ``expires_at``/``revoked_at`` round-trip through the DB column as naive
    datetimes on SQLite (and any ``timestamp without time zone`` column), so a
    stored value can come back tz-less even though writers only ever store
    aware UTC. Comparing a naive stored value against ``datetime.now(UTC)``
    raises TypeError — normalize before comparing (#1575).
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class SpendSessionService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _audit(
        self,
        agent_id: str,
        event: str,
        *,
        session_id: str | None = None,
        amount_ait: Decimal | None = None,
        op: str | None = None,
        ref: str | None = None,
    ) -> None:
        row = WalletAuditLog(
            id=f"audit_{uuid4().hex[:8]}",
            agent_id=agent_id,
            session_id=session_id,
            event=event,
            amount_ait=amount_ait,
            op=op,
            ref=ref,
        )
        self.session.add(row)
        self._prune_audit_log(agent_id)

    def _prune_audit_log(self, agent_id: str) -> None:
        """Keep only the newest ``_MAX_AUDIT_ROWS_PER_AGENT`` audit rows (#3882).

        Runs inside ``_audit`` on every session op — the autoflush before
        the DELETE makes the just-added row visible to the keep-subquery,
        and its fresh ``created_at`` puts it inside the retained window.
        """
        # Table columns, not ORM attributes: sqlmodel fields type as plain
        # python types for mypy, so .not_in/.desc on them fail the ratchet.
        tbl = WalletAuditLog.__table__  # type: ignore[attr-defined]
        keep = (
            select(tbl.c.id)
            .where(tbl.c.agent_id == agent_id)
            .order_by(desc(tbl.c.created_at), desc(tbl.c.id))
            .limit(_MAX_AUDIT_ROWS_PER_AGENT)
        )
        self.session.execute(
            delete(WalletAuditLog).where(
                tbl.c.agent_id == agent_id,
                tbl.c.id.not_in(keep.scalar_subquery()),
            )
        )

    def create_session(
        self,
        agent_id: str,
        owner_address: str,
        chain_id: int,
        cap_ait: Decimal,
        allowed_ops: list[str],
        expires_at: datetime | None,
    ) -> AgentSpendSession:
        _validate_cap_ait(cap_ait)
        _validate_expires_at(expires_at)
        for op in allowed_ops:
            if op not in ALLOWED_PERMISSIONS:
                raise ValueError(f"unsupported spend operation: {op}")
        row = AgentSpendSession(
            agent_id=agent_id,
            owner_address=owner_address,
            chain_id=chain_id,
            cap_ait=cap_ait,
            allowed_ops=allowed_ops,
            expires_at=expires_at,
        )
        self.session.add(row)
        self._audit(agent_id, "session.create", session_id=row.id, amount_ait=cap_ait)
        self.session.commit()
        self.session.refresh(row)
        logger.info("Created spend session %s for agent %s", row.id, agent_id)
        return row

    def list_sessions(self, agent_id: str, include_revoked: bool = False) -> list[AgentSpendSession]:
        stmt = select(AgentSpendSession).where(AgentSpendSession.agent_id == agent_id)
        if not include_revoked:
            stmt = stmt.where(AgentSpendSession.revoked_at.is_(None))  # type: ignore[union-attr]
        return list(
            self.session.exec(
                stmt.order_by(desc(AgentSpendSession.created_at)).limit(_MAX_LISTED_SESSIONS)  # type: ignore[arg-type]
            ).all()
        )

    def revoke_session(self, agent_id: str, session_id: str) -> AgentSpendSession:
        row = self.session.get(AgentSpendSession, session_id)
        if row is None or row.agent_id != agent_id:
            raise ValueError("spend session not found")
        if row.revoked_at is not None:
            return row
        row.revoked_at = datetime.now(UTC)
        self._audit(agent_id, "session.revoke", session_id=session_id)
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)
        return row

    def _load_session_for_update(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        operation: str,
        amount: Decimal,
    ) -> AgentSpendSession:
        if operation not in ALLOWED_PERMISSIONS:
            raise ValueError(f"unsupported spend operation: {operation}")
        stmt = (
            select(AgentSpendSession)
            .where(AgentSpendSession.id == session_id, AgentSpendSession.agent_id == agent_id)
            .with_for_update()
        )
        row = self.session.exec(stmt).first()
        if row is None:
            raise SpendSessionCapError("spend session not found")
        if row.revoked_at is not None:
            raise SpendSessionCapError("spend session revoked")
        if row.chain_id != chain_id:
            raise SpendSessionCapError("spend session chain mismatch")
        now = datetime.now(UTC)
        if row.expires_at is not None and _as_aware_utc(row.expires_at) <= now:
            raise SpendSessionCapError("spend session expired")
        if operation not in row.allowed_ops:
            raise SpendSessionCapError("operation not allowed for session")
        if amount <= 0:
            raise SpendSessionCapError("amount must be positive")
        new_used = row.used_ait + amount
        if new_used > row.cap_ait:
            raise SpendSessionCapError("session spend cap exceeded")
        return row

    def validate_consume(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        amount: Decimal,
        operation: str,
    ) -> None:
        """Check session cap and state without mutating used_ait."""
        self._load_session_for_update(session_id, agent_id, chain_id, operation, amount)

    def apply_consume(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Increment used_ait and write spend.ok after a successful transfer (no commit)."""
        row = self._load_session_for_update(session_id, agent_id, chain_id, operation, amount)
        new_used = row.used_ait + amount
        self.session.exec(
            update(AgentSpendSession)
            .where(AgentSpendSession.id == session_id)  # type: ignore[arg-type]
            .values(used_ait=new_used)
        )
        self._audit(
            agent_id,
            "spend.ok",
            session_id=session_id,
            amount_ait=amount,
            op=operation,
            ref=ref,
        )

    def consume(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Validate, apply, and commit (unit tests and direct callers)."""
        self.validate_consume(session_id, agent_id, chain_id, amount, operation)
        self.apply_consume(session_id, agent_id, chain_id, amount, operation, ref=ref)
        self.session.commit()

    def claim_consume(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Reserve ``amount`` against the session cap and commit BEFORE the
        chain call (#2815).

        ``apply_consume`` runs after ``adapter.execute_transaction``, so a
        crash or commit failure between the broadcast and the accounting
        commit moved AIT on-chain while ``used_ait`` never recorded it —
        the cap then under-counted permanently. Claiming first makes the
        reservation durable before any funds can move; the caller releases
        it only on a definite pre-send failure.
        """
        row = self._load_session_for_update(session_id, agent_id, chain_id, operation, amount)
        new_used = row.used_ait + amount
        self.session.exec(
            update(AgentSpendSession)
            .where(AgentSpendSession.id == session_id)  # type: ignore[arg-type]
            .values(used_ait=new_used)
        )
        self._audit(
            agent_id,
            "spend.claim",
            session_id=session_id,
            amount_ait=amount,
            op=operation,
            ref=ref,
        )
        self.session.commit()

    def release_claim(
        self,
        session_id: str,
        agent_id: str,
        chain_id: int,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Return a claimed reservation after a definite pre-send failure.

        Only for failures where the chain call provably never broadcast —
        the adapters raise ``ValueError`` for validation before signing.
        An ambiguous outcome must keep the claim instead (#2815).
        """
        stmt = (
            select(AgentSpendSession)
            .where(AgentSpendSession.id == session_id, AgentSpendSession.agent_id == agent_id)
            .with_for_update()
        )
        row = self.session.exec(stmt).first()
        if row is None or row.chain_id != chain_id:
            raise SpendSessionCapError("spend session not found")
        new_used = row.used_ait - amount
        if new_used < 0:
            new_used = Decimal("0")
        self.session.exec(
            update(AgentSpendSession)
            .where(AgentSpendSession.id == session_id)  # type: ignore[arg-type]
            .values(used_ait=new_used)
        )
        self._audit(
            agent_id,
            "spend.released",
            session_id=session_id,
            amount_ait=amount,
            op=operation,
            ref=ref,
        )
        self.session.commit()

    def confirm_consume(
        self,
        session_id: str,
        agent_id: str,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Record the settled spend after the chain call returned a tx hash.

        ``used_ait`` was already reserved by ``claim_consume`` — this only
        writes the ``spend.ok`` audit row (committed by the caller).
        """
        self._audit(
            agent_id,
            "spend.ok",
            session_id=session_id,
            amount_ait=amount,
            op=operation,
            ref=ref,
        )

    def note_ambiguous_consume(
        self,
        session_id: str,
        agent_id: str,
        amount: Decimal,
        operation: str,
        ref: str | None = None,
    ) -> None:
        """Audit an ambiguous chain outcome and keep the reservation.

        The transaction may have landed — releasing the claim would
        under-count the cap, so it stays and the event is recorded for
        reconciliation (#2815).
        """
        self._audit(
            agent_id,
            "spend.ambiguous",
            session_id=session_id,
            amount_ait=amount,
            op=operation,
            ref=ref,
        )
        self.session.commit()
