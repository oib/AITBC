"""Pins for HUB2-ECON-1 (#3136): economy summary actuals vs reference.

The hard requirement: actual economic activity is never presented
interchangeably with estimates or reference values. These tests seed real
rows and assert the ``actuals`` block is pure SQL aggregate while
chain-level/simulated figures stay under ``reference``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlmodel import Session

from aitbc_shared import JobPayment, MarketOffer, PaymentEscrow
from coordinator_api.contexts.analytics.services.economy import EconomyAnalyticsService
from coordinator_api.contexts.ecosystem.domain.ecosystem import EcosystemMetrics
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.market.domain.gpu_market import GPUBooking, GPURegistry
from coordinator_api.contexts.payments.domain.escrow_refund_relay import EscrowRefundRelay
from coordinator_api.contexts.payments.domain.escrow_relay import EscrowRelay
from coordinator_api.contexts.payments.domain.escrow_release_relay import EscrowReleaseRelay


def _service(db_session: Session) -> EconomyAnalyticsService:
    return EconomyAnalyticsService(db_session)


def test_empty_database_returns_zero_actuals_and_reference_block(db_session: Session) -> None:
    out = _service(db_session).summary()

    assert out["actuals"]["compute"]["gpu_units"]["registered"] == 0
    assert out["actuals"]["compute"]["compute_hours"] == {
        "booked": 0.0,
        "delivered": 0.0,
        "in_flight": 0.0,
    }
    assert out["actuals"]["jobs"]["by_state"]["total"] == 0
    assert out["actuals"]["escrow"] == {"created": 0, "released": 0, "refunded": 0}
    assert out["actuals"]["payments_ait"]["job_payments_by_status"] == {}
    assert out["actuals"]["payments_ait"]["escrow_locked"] == "0.00000000"
    assert out["actuals"]["pricing"]["avg_realized_price_per_gpu_hour"] is None

    # Chain-level metrics are declared unavailable, never estimated.
    unavailable = out["reference"]["unavailable_actuals"]
    assert unavailable["ait_issued_total"]["value"] is None
    assert "chain state" in unavailable["ait_issued_total"]["authoritative_source"]
    assert out["reference"]["ecosystem_snapshot"] is None


def test_compute_and_booking_aggregates(db_session: Session) -> None:
    db_session.add(GPURegistry(miner_id="m1", model="RTX4090", memory_gb=24, status="available"))
    db_session.add(GPURegistry(miner_id="m1", model="A100", memory_gb=80, status="booked"))
    db_session.add(GPURegistry(miner_id="m2", model="RTX3060", memory_gb=12, status="offline"))
    db_session.add(
        GPUBooking(
            gpu_id="gpu_1",
            client_id="client1",
            duration_hours=2.0,
            total_cost=Decimal("0.50"),
            status="completed",
        )
    )
    db_session.add(
        GPUBooking(
            gpu_id="gpu_2",
            client_id="client1",
            duration_hours=1.0,
            total_cost=Decimal("0.25"),
            status="active",
        )
    )
    db_session.add(
        GPUBooking(
            gpu_id="gpu_3",
            client_id="client1",
            duration_hours=5.0,
            total_cost=Decimal("9.99"),
            status="cancelled",
        )
    )
    db_session.commit()

    compute = _service(db_session).summary()["actuals"]["compute"]

    assert compute["gpu_units"]["registered"] == 3
    assert compute["gpu_units"]["available"] == 1
    assert compute["gpu_units"]["booked"] == 1
    assert compute["gpu_units"]["offline"] == 1
    assert compute["gpu_units"]["memory_gb"] == 116
    # Cancelled bookings never delivered compute — excluded from booked hours.
    assert compute["compute_hours"] == {"booked": 3.0, "delivered": 2.0, "in_flight": 1.0}
    assert compute["bookings"] == {"completed": 1, "active": 1, "cancelled": 1}


def test_job_state_buckets(db_session: Session) -> None:
    for state in ("COMPLETED", "FAILED", "RUNNING", "CANCELED", "EXPIRED", "WEIRD"):
        db_session.add(Job(client_id="client1", state=state, payload={}))
    db_session.commit()

    jobs = _service(db_session).summary()["actuals"]["jobs"]["by_state"]

    assert jobs["total"] == 6
    assert jobs["completed"] == 1
    assert jobs["failed"] == 1
    assert jobs["pending"] == 1  # RUNNING buckets as pending, same as monitoring
    assert jobs["canceled"] == 1
    assert jobs["expired"] == 1
    assert jobs["other"] == 1


def test_escrow_and_payment_aggregates(db_session: Session) -> None:
    db_session.add(EscrowRelay(client_id="client1", job_id="j1", lock_hash="a" * 64))
    db_session.add(EscrowReleaseRelay(client_id="client1", job_id="j1"))
    db_session.add(EscrowRefundRelay(client_id="client1", job_id="j2"))
    db_session.add(JobPayment(job_id="j1", amount=Decimal("1.5"), status="released"))
    db_session.add(JobPayment(job_id="j2", amount=Decimal("0.5"), status="released"))
    db_session.add(JobPayment(job_id="j3", amount=Decimal("2.0"), status="pending"))
    db_session.add(PaymentEscrow(payment_id="p1", amount=Decimal("3.25"), address="0xabc"))
    db_session.add(
        PaymentEscrow(
            payment_id="p2",
            amount=Decimal("9.99"),
            address="0xdef",
            is_active=False,
        )
    )
    db_session.commit()

    out = _service(db_session).summary()["actuals"]

    assert out["escrow"] == {"created": 1, "released": 1, "refunded": 1}
    assert out["payments_ait"]["unit"] == "AIT"
    assert out["payments_ait"]["job_payments_by_status"] == {
        "released": "2.00000000",
        "pending": "2.00000000",
    }
    # Only the active, unreleased, unrefunded escrow counts as locked.
    assert out["payments_ait"]["escrow_locked"] == "3.25000000"


def test_pricing_aggregates(db_session: Session) -> None:
    db_session.add(
        MarketOffer(provider="0xp", capacity=1, price=Decimal("0"), status="available", price_per_hour=Decimal("0.10"))
    )
    db_session.add(
        MarketOffer(provider="0xq", capacity=1, price=Decimal("0"), status="available", price_per_hour=Decimal("0.30"))
    )
    db_session.add(
        MarketOffer(provider="0xr", capacity=1, price=Decimal("0"), status="withdrawn", price_per_hour=Decimal("9"))
    )
    db_session.add(GPURegistry(miner_id="m1", model="RTX4090", price_per_hour=Decimal("0.20")))
    # Realized: (0.50+0.25) / (2.0+1.0) = 0.25 per GPU-hour.
    db_session.add(
        GPUBooking(gpu_id="g1", client_id="client1", duration_hours=2.0, total_cost=Decimal("0.50"), status="completed")
    )
    db_session.add(
        GPUBooking(gpu_id="g2", client_id="client1", duration_hours=1.0, total_cost=Decimal("0.25"), status="completed")
    )
    # Active booking must not enter the realized average.
    db_session.add(
        GPUBooking(gpu_id="g3", client_id="client1", duration_hours=1.0, total_cost=Decimal("5.00"), status="active")
    )
    db_session.commit()

    pricing = _service(db_session).summary()["actuals"]["pricing"]

    assert pricing["avg_realized_price_per_gpu_hour"] == "0.25000000"
    assert pricing["avg_listed_offer_price_per_gpu_hour"] == "0.20000000"
    assert pricing["avg_registered_gpu_price_per_gpu_hour"] == "0.20000000"


def test_window_days_excludes_old_rows(db_session: Session) -> None:
    old = datetime.now(UTC) - timedelta(days=30)
    db_session.add(Job(client_id="client1", state="COMPLETED", requested_at=old, payload={}))
    db_session.add(Job(client_id="client1", state="FAILED", payload={}))
    db_session.add(
        GPUBooking(
            gpu_id="g1",
            client_id="client1",
            duration_hours=4.0,
            total_cost=Decimal("1.00"),
            status="completed",
            created_at=old,
        )
    )
    db_session.add(
        GPUBooking(
            gpu_id="g2",
            client_id="client1",
            duration_hours=1.0,
            total_cost=Decimal("0.50"),
            status="completed",
        )
    )
    db_session.commit()

    out = _service(db_session).summary(days=7)

    assert out["window_days"] == 7
    jobs = out["actuals"]["jobs"]["by_state"]
    assert jobs["total"] == 1
    assert jobs["failed"] == 1
    assert out["actuals"]["compute"]["compute_hours"]["delivered"] == 1.0

    full = _service(db_session).summary()
    assert full["actuals"]["jobs"]["by_state"]["total"] == 2
    assert full["actuals"]["compute"]["compute_hours"]["delivered"] == 5.0


def test_ecosystem_snapshot_is_reference_not_actual(db_session: Session) -> None:
    db_session.add(
        EcosystemMetrics(
            period_type="daily",
            total_staked=123.45,
            metrics_data={"simulated_metric": 42},
            timestamp=datetime.now(UTC),
        )
    )
    db_session.commit()

    out = _service(db_session).summary()

    snapshot = out["reference"]["ecosystem_snapshot"]
    assert snapshot is not None
    assert snapshot["simulated"] is True
    assert snapshot["metrics"] == {"simulated_metric": 42}
    # The simulated snapshot must not leak into actuals.
    assert "ecosystem" not in str(out["actuals"])


def test_route_returns_summary(client) -> None:
    resp = client.get("/v1/analytics/economy/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert "actuals" in body and "reference" in body
    assert body["reference"]["unavailable_actuals"]["ait_issued_total"]["value"] is None


def test_route_window_param_validated(client) -> None:
    assert client.get("/v1/analytics/economy/summary?days=0").status_code == 422
    assert client.get("/v1/analytics/economy/summary?days=3651").status_code == 422
    assert client.get("/v1/analytics/economy/summary?days=30").status_code == 200
