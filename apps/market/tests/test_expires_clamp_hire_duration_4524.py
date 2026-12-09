"""#4524 pins — expires_at clamped to the declared hire duration + margin.

Incident shape: days=1 with expires_at=+365d locked buyer escrow for up to a
year after provable job death, since refund of an open job requires expiry.
The clamp resolves contradictory inputs toward the declared duration:
ceiling = requested_at + days + max(24h, 2*days) — a ceiling, never a floor.
"""

import pytest

from datetime import UTC, datetime, timedelta

from market_service.domain.market import MarketJob
from market_service.services.market_service.jobs import _JobsMixin

_clamp = _JobsMixin._clamp_expires_to_hire_duration

T0 = datetime(2026, 1, 1, 12, 0, 0)


def _job(days, expires_dt, requested=T0):
    return MarketJob(
        id="j" + "0" * 31,
        buyer_address="0x" + "1" * 40,
        payload={"days": days} if days is not None else {},
        requested_at=requested,
        expires_at=expires_dt,
    )


class TestClamp:
    def test_incident_shape_clamped(self):
        """days=1 + expires=+365d clamps to requested + 1d + 48h = 3 days."""
        job = _job(1, T0 + timedelta(days=365))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=3)

    def test_coherent_long_hire_passes_through(self):
        """days=365 with expires=+365d: ceiling is 365d + 730d — untouched."""
        job = _job(365, T0 + timedelta(days=365))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=365)

    def test_shorter_input_passes_through(self):
        """Ceiling is never a floor: buyer input below the ceiling is kept."""
        job = _job(10, T0 + timedelta(days=2))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=2)

    def test_margin_floor_is_24h(self):
        """Fractional days: days=0.5 → margin = max(24h, 24h) = 24h, ceiling = 1.5d."""
        job = _job(0.5, T0 + timedelta(days=30))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=1, hours=12)

    def test_no_days_no_clamp(self):
        """No declared duration → no clamp (the #2326 ceiling is the bound)."""
        job = _job(None, T0 + timedelta(days=300))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=300)

    def test_invalid_days_no_clamp(self):
        job = _job("garbage", T0 + timedelta(days=300))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=300)

    def test_no_expires_noop(self):
        job = _job(1, None)
        _clamp(job)
        assert job.expires_at is None

    def test_margin_scales_for_multi_day(self):
        """days=7 → margin = 14d, ceiling = 21d."""
        job = _job(7, T0 + timedelta(days=60))
        _clamp(job)
        assert job.expires_at == T0 + timedelta(days=21)


class TestWiring:
    """The clamp must fire inside the real creation path — the helper-direct
    pins above cannot see an unwired call site (the #4508 lesson)."""

    @pytest.mark.asyncio
    async def test_create_market_job_applies_clamp(self):
        from market_service.services.market_service import MarketService
        from market_service.storage import get_session_context

        async with get_session_context() as session:
            service = MarketService(session)
            created = await service.create_market_job(
                {
                    "service_type": "ipfs",
                    "buyer_address": "0x" + "33" * 20,
                    "provider_address": "0x" + "44" * 20,
                    "expires_at": (datetime.now(UTC) + timedelta(days=365)).isoformat(),
                    "payload": {"days": 1, "cid": "Qm4524wire"},
                    "payment": {"amount": "1.0"},
                }
            )
            exp = datetime.fromisoformat(str(created["expires_at"]))
            delta = exp - datetime.now(UTC).replace(tzinfo=None)
            # clamped to days + margin = 1d + 48h = 3d, not the year-long input
            assert delta < timedelta(days=4), f"expires_at not clamped: {delta}"
            assert delta > timedelta(days=2), f"expires_at over-clamped: {delta}"

    @pytest.mark.asyncio
    async def test_create_market_job_coherent_input_untouched(self):
        from market_service.services.market_service import MarketService
        from market_service.storage import get_session_context

        async with get_session_context() as session:
            service = MarketService(session)
            created = await service.create_market_job(
                {
                    "service_type": "ipfs",
                    "buyer_address": "0x" + "55" * 20,
                    "provider_address": "0x" + "66" * 20,
                    "expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
                    "payload": {"days": 30, "cid": "Qm4524coh"},
                    "payment": {"amount": "1.0"},
                }
            )
            exp = datetime.fromisoformat(str(created["expires_at"]))
            delta = exp - datetime.now(UTC).replace(tzinfo=None)
            assert timedelta(days=29) < delta < timedelta(days=31), f"coherent input mutated: {delta}"
