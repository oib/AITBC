"""#3222: match score must apply the latency weight, a real capability
factor, and a price normalization that distinguishes realistic prices —
the old min(1, 1/price) saturated for every price <= 1 AIT and latency
was never read, so slow/fast and cheap/mid miners ranked identically."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from poolhub.repositories.miner_repository import MinerRepository
from poolhub.settings import settings


def _repo() -> MinerRepository:
    return MinerRepository(session=None, redis=None)  # type: ignore[arg-type]


def _miner(**overrides) -> SimpleNamespace:
    base = {
        "max_parallel": 4,
        "base_price": Decimal("0.01"),
        "trust_score": 0.5,
        "gpu_vram_gb": 24.0,
        "ram_gb": 64.0,
        "cpu_cores": 16,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _status(queue_len: int = 0, latency_ms: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(queue_len=queue_len, avg_latency_ms=latency_ms)


class TestSaturationFactor:
    def test_price_factor_no_longer_saturates(self):
        f = MinerRepository._saturation_factor
        cheap, mid, dear = f(0.001, 0.01), f(0.01, 0.01), f(0.10, 0.01)
        # Old code gave all three 1.0 (1/p >= 1 for p <= 1).
        assert cheap > mid > dear
        assert mid == pytest.approx(0.5)

    def test_zero_and_negative_value_score_perfect(self):
        f = MinerRepository._saturation_factor
        assert f(0.0, 0.01) == 1.0
        assert f(-1.0, 0.01) == 1.0

    def test_factor_stays_in_unit_interval(self):
        f = MinerRepository._saturation_factor
        for value in (0.0, 0.001, 0.01, 1.0, 1e6):
            assert 0.0 < f(value, 0.01) <= 1.0


class TestScoreComposition:
    def test_latency_weight_changes_ranking(self):
        repo = _repo()
        fast = repo._compute_score(_miner(), _status(latency_ms=50))
        slow = repo._compute_score(_miner(), _status(latency_ms=5000))
        # Old code: identical — ScoreWeights.latency was never read.
        assert fast > slow

    def test_missing_latency_is_neutral_not_perfect(self):
        repo = _repo()
        unknown = repo._compute_score(_miner(), _status(latency_ms=None))
        instant = repo._compute_score(_miner(), _status(latency_ms=0))
        assert instant > unknown

    def test_capability_factor_varies_with_hardware(self):
        repo = _repo()
        beast = repo._compute_score(_miner(), _status())
        weak = repo._compute_score(_miner(gpu_vram_gb=4.0, ram_gb=8.0, cpu_cores=2), _status())
        # Old code: identical — capability weight was a constant 1.0.
        assert beast > weak

    def test_cheap_and_mid_price_no_longer_tie(self):
        repo = _repo()
        cheap = repo._compute_score(_miner(base_price=Decimal("0.001")), _status())
        mid = repo._compute_score(_miner(base_price=Decimal("0.05")), _status())
        assert cheap > mid

    def test_score_stays_within_weight_sum(self):
        w = settings.default_score_weights
        repo = _repo()
        score = repo._compute_score(_miner(trust_score=1.0, base_price=Decimal("0")), _status(queue_len=-5, latency_ms=0))
        assert score <= w.capability + w.price + w.latency + w.load + w.trust + 1e-9
