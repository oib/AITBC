"""Economy analytics service — actuals strictly separated from reference values.

HUB2-ECON-1 (#3136): every figure under ``actuals`` is a SQL aggregate over
coordinator-api tables. Anything that cannot be measured here (chain-level
issuance/transfers, simulated ecosystem snapshots) is reported under
``reference`` with an explicit basis — never blended into actuals.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func
from sqlmodel import Session, select

from aitbc_shared import JobPayment, MarketOffer, PaymentEscrow

from ...ecosystem.domain.ecosystem import EcosystemMetrics
from ...infrastructure.domain.job import Job
from ...market.domain.gpu_market import GPUBooking, GPURegistry
from ...payments.domain.escrow_refund_relay import EscrowRefundRelay
from ...payments.domain.escrow_relay import EscrowRelay
from ...payments.domain.escrow_release_relay import EscrowReleaseRelay

# Metrics whose ground truth lives on-chain, not in this database. They are
# declared unavailable rather than estimated so the dashboard can never
# present a guess as an actual.
_UNAVAILABLE_ACTUALS: dict[str, dict[str, str | None]] = {
    "ait_issued_total": {
        "value": None,
        "authoritative_source": "blockchain-node chain state",
    },
    "ait_transferred_total": {
        "value": None,
        "authoritative_source": "blockchain-node chain state",
    },
    "total_staked": {
        "value": None,
        "authoritative_source": "staking contract / chain state",
    },
}

_JOB_BUCKETS = {
    "COMPLETED": "completed",
    "FAILED": "failed",
    "QUEUED": "pending",
    "ASSIGNED": "pending",
    "RUNNING": "pending",
    "CANCELED": "canceled",
    "EXPIRED": "expired",
}

_PRICE_QUANT = Decimal("0.00000001")


def _dec(value: Any) -> Decimal | None:
    """Normalize a SQL aggregate to Decimal; None stays None."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _money(value: Decimal | None) -> str | None:
    """Serialize money as a string — never a JSON float."""
    if value is None:
        return None
    return format(value.quantize(_PRICE_QUANT), "f")


def _f(value: Decimal | None) -> float | None:
    """Hours/quantities are counts of time, not money — float is honest here."""
    return float(value) if value is not None else None


def _since(days: int | None) -> datetime | None:
    if days is None:
        return None
    return datetime.now(UTC) - timedelta(days=days)


class EconomyAnalyticsService:
    """Read-side aggregates for the compute-economy dashboard."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def summary(self, days: int | None = None) -> dict[str, Any]:
        cutoff = _since(days)
        return {
            "as_of": datetime.now(UTC).isoformat(),
            "window_days": days,
            "actuals": {
                "compute": self._compute(cutoff),
                "jobs": self._jobs(cutoff),
                "escrow": self._escrow(cutoff),
                "payments_ait": self._payments(cutoff),
                "pricing": self._pricing(),
            },
            "reference": self._reference(),
            "sources": {
                "compute": "gpu_registry, gpu_bookings",
                "jobs": "job",
                "escrow": "escrow_relay, escrow_release_relay, escrow_refund_relay",
                "payments_ait": "job_payments, payment_escrows",
                "pricing": "gpu_bookings, marketplaceoffer, gpu_registry",
                "reference": "ecosystem_metrics (simulated snapshot) + chain-state pointers",
            },
        }

    # -- actuals ---------------------------------------------------------

    def _compute(self, cutoff: datetime | None) -> dict[str, Any]:
        gpu_rows = self.session.exec(
            select(GPURegistry.status, func.count(), func.coalesce(func.sum(GPURegistry.memory_gb), 0)).group_by(
                GPURegistry.status
            )
        ).all()
        units = {"registered": 0, "available": 0, "booked": 0, "offline": 0, "memory_gb": 0}
        for status, count, mem in gpu_rows:
            units["registered"] += count
            units["memory_gb"] += int(mem or 0)
            key = (status or "").lower()
            if key in ("available", "booked", "offline"):
                units[key] += count

        booking_q = select(GPUBooking.status, func.coalesce(func.sum(GPUBooking.duration_hours), 0)).group_by(
            GPUBooking.status
        )
        if cutoff is not None:
            booking_q = booking_q.where(GPUBooking.created_at >= cutoff)
        hours = {"booked": Decimal("0"), "delivered": Decimal("0"), "in_flight": Decimal("0")}
        counts = {"completed": 0, "active": 0, "cancelled": 0}
        for status, total in self.session.exec(booking_q).all():
            key = (status or "").lower()
            amount = _dec(total) or Decimal("0")
            if key == "completed":
                hours["delivered"] += amount
                counts["completed"] += 1
            elif key == "active":
                hours["in_flight"] += amount
                counts["active"] += 1
            elif key == "cancelled":
                counts["cancelled"] += 1
                continue
            hours["booked"] += amount

        return {
            "gpu_units": units,
            "compute_hours": {
                # GPUBooking.duration_hours is the recorded sold/delivered
                # GPU-hour quantity — contributed and consumed are the same
                # events seen from provider and client side.
                "booked": _f(hours["booked"]),
                "delivered": _f(hours["delivered"]),
                "in_flight": _f(hours["in_flight"]),
            },
            "bookings": counts,
        }

    def _jobs(self, cutoff: datetime | None) -> dict[str, Any]:
        buckets = {"total": 0, "completed": 0, "failed": 0, "pending": 0, "canceled": 0, "expired": 0, "other": 0}
        q = select(Job.state, func.count())
        if cutoff is not None:
            q = q.where(Job.requested_at >= cutoff)
        q = q.group_by(Job.state)
        for state, count in self.session.exec(q).all():
            buckets["total"] += count
            buckets[_JOB_BUCKETS.get((state or "").upper(), "other")] += count
        return {"by_state": buckets}

    def _escrow(self, cutoff: datetime | None) -> dict[str, Any]:
        def _count(model: Any) -> int:
            q = select(func.count()).select_from(model)
            if cutoff is not None:
                q = q.where(model.created_at >= cutoff)
            return int(self.session.exec(q).one() or 0)

        return {
            "created": _count(EscrowRelay),
            "released": _count(EscrowReleaseRelay),
            "refunded": _count(EscrowRefundRelay),
        }

    def _payments(self, cutoff: datetime | None) -> dict[str, Any]:
        by_status: dict[str, str] = {}
        q = select(JobPayment.status, func.coalesce(func.sum(JobPayment.amount), 0), func.count()).group_by(JobPayment.status)
        if cutoff is not None:
            q = q.where(JobPayment.created_at >= cutoff)
        for status, total, _count in self.session.exec(q).all():
            by_status[status or "unknown"] = _money(_dec(total)) or "0"

        locked_q = select(func.coalesce(func.sum(PaymentEscrow.amount), 0)).where(
            PaymentEscrow.is_active == True,  # noqa: E712
            PaymentEscrow.is_released == False,  # noqa: E712
            PaymentEscrow.is_refunded == False,  # noqa: E712
        )
        locked = _money(_dec(self.session.exec(locked_q).one()))
        return {
            "unit": "AIT",
            "job_payments_by_status": by_status,
            "escrow_locked": locked,
        }

    def _pricing(self) -> dict[str, Any]:
        # Realized: total_cost / duration_hours over completed bookings —
        # summed in SQL so the endpoint never loads booking rows.
        cost_total, hours_total = self.session.exec(
            select(
                func.coalesce(func.sum(GPUBooking.total_cost), 0),
                func.coalesce(func.sum(GPUBooking.duration_hours), 0),
            ).where(GPUBooking.status == "completed", GPUBooking.duration_hours > 0)
        ).one()
        cost = _dec(cost_total) or Decimal("0")
        hours = _dec(hours_total) or Decimal("0")
        realized = (cost / hours).quantize(_PRICE_QUANT) if hours > 0 else None

        listed = self._avg_decimal(MarketOffer.price_per_hour, MarketOffer.status == "available")
        registered = self._avg_decimal(GPURegistry.price_per_hour)
        return {
            "avg_realized_price_per_gpu_hour": _money(realized),
            "avg_listed_offer_price_per_gpu_hour": _money(listed),
            "avg_registered_gpu_price_per_gpu_hour": _money(registered),
        }

    def _avg_decimal(self, column: Any, *where: Any) -> Decimal | None:
        q = select(column)
        for clause in where:
            q = q.where(clause)
        total = Decimal("0")
        n = 0
        for value in self.session.exec(q).all():
            v = _dec(value)
            if v is not None:
                total += v
                n += 1
        if n == 0:
            return None
        return (total / n).quantize(_PRICE_QUANT)

    # -- reference ---------------------------------------------------------

    def _reference(self) -> dict[str, Any]:
        snapshot = self.session.exec(
            select(EcosystemMetrics).order_by(desc(EcosystemMetrics.timestamp)).limit(1)  # type: ignore[arg-type]
        ).first()
        return {
            "note": (
                "Reference values only — simulated snapshots and chain-level "
                "metrics that this service cannot measure. Never present these "
                "as actuals."
            ),
            "ecosystem_snapshot": (
                {
                    "basis": "simulated",
                    "simulated": True,
                    "captured_at": snapshot.timestamp.isoformat(),
                    "metrics": snapshot.metrics_data or {},
                }
                if snapshot is not None
                else None
            ),
            "unavailable_actuals": _UNAVAILABLE_ACTUALS,
        }
