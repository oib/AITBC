"""Unit tests for v0.13.0 Agent B deliverables."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _import_module(module_path: str, package_dir: Path) -> ModuleType:
    """Import a module by adding ``package_dir`` to ``sys.path``."""
    if str(package_dir) not in sys.path:
        sys.path.insert(0, str(package_dir))
    return __import__(module_path, fromlist=["__name__"])


def test_yield_adapter_registry_and_harvest() -> None:
    """The yield registry returns adapters and the demo adapter compounds rewards."""
    pytest.importorskip("coordinator_api.contexts.agent_economics.yield_adapter")
    ya = _import_module(
        "coordinator_api.contexts.agent_economics.yield_adapter",
        REPO_ROOT / "apps/coordinator-api/src",
    )

    assert "demo_staking" in ya.yield_registry.list_adapters()
    adapter = ya.DemoStakingAdapter(apy=Decimal("10"))
    position = ya.YieldPosition(
        venue=ya.YieldVenue.STAKING,
        agent_id="agent-1",
        principal=Decimal("100"),
        rewards=Decimal("5"),
    )
    harvested = adapter.harvest(position)
    assert harvested == Decimal("5")
    assert position.principal == Decimal("105")
    assert position.rewards == Decimal("0")


def test_risk_circuit_breaker_and_solvency() -> None:
    """Risk stubs compute scores and trip circuit breakers under simulated stress."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from aitbc.risk import CircuitBreaker, CircuitState, MarketStressEvent, SolvencyEngine
    from aitbc.risk.scoring import RiskCategory, RiskScore

    score = RiskScore(entity_id="provider-1", category=RiskCategory.PROVIDER, score=0.85)
    assert score.level.value == "critical"

    breaker = CircuitBreaker(name="market-stress", threshold=Decimal("70"))
    breaker.record(MarketStressEvent(event_id="evt-1", stress_score=Decimal("80"), timestamp=datetime.now(UTC)))
    assert breaker.state == CircuitState.OPEN
    assert not breaker.can_execute()

    engine = SolvencyEngine()
    report = engine.assess("provider-1", Decimal("100"), Decimal("120"))
    assert not report.is_solvent
    assert "liquidate_or_appeal" in report.recommendations
