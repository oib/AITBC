"""#3882 pins: coordinator-api residual bounds (MEM-COORD-RESIDUAL-1).

Live items:
- AgentPerformanceProfile.performance_history capped on append (was an
  unbounded whole-column JSON rewrite per metrics POST).
- SpendSessionService: list_sessions LIMIT + WalletAuditLog per-agent
  count-based prune-on-write.
- OracleService/ AggregatedPriceFeed.set_manual_price rejects new pairs
  past _MAX_ORACLE_PAIRS.

Dormant items with trivial caps applied here too:
- StrategyOptimizer.performance_history per-strategy list cap.
- CrossChainReputationService.cross_chain_syncs append-only list cap.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlmodel import Session, select

from coordinator_api.contexts.agent_coordination.domain.agent_performance import AgentPerformanceProfile
from coordinator_api.contexts.agent_coordination.services import performance as performance_module
from coordinator_api.contexts.agent_coordination.services.performance import AgentPerformanceService
from coordinator_api.contexts.agent_identity.domain.agent_identity import AgentIdentity, WalletAuditLog
from coordinator_api.contexts.agent_identity.services import spend_session_service as spend_module
from coordinator_api.contexts.agent_identity.services.spend_session_service import SpendSessionService
from coordinator_api.contexts.blockchain.services import oracle_service as oracle_module
from coordinator_api.contexts.blockchain.services.oracle_service import AggregatedPriceFeed
from coordinator_api.contexts.trading.domain import pricing_strategies as pricing_module
from coordinator_api.contexts.trading.domain.pricing_strategies import (
    PricingStrategy,
    PricingStrategyConfig,
    StrategyOptimizer,
    StrategyParameters,
)


@pytest.fixture
def perf_svc(db_session: Session) -> AgentPerformanceService:
    return AgentPerformanceService(db_session)


class TestPerformanceHistoryCap:
    async def test_history_capped_on_append(self, perf_svc: AgentPerformanceService, monkeypatch) -> None:
        monkeypatch.setattr(performance_module, "_MAX_PERFORMANCE_HISTORY", 3)
        await perf_svc.create_performance_profile("ag-cap", "agent")
        for i in range(6):
            await perf_svc.update_performance_metrics("ag-cap", {"accuracy": float(i)})
        profile = await perf_svc.get_comprehensive_profile("ag-cap")
        history = profile["performance_history"]
        assert len(history) == 3
        # Keeps the freshest entries, in order.
        assert [h["metrics"]["accuracy"] for h in history] == [3.0, 4.0, 5.0]

    async def test_profile_row_stays_bounded(self, perf_svc: AgentPerformanceService, db_session: Session) -> None:
        await perf_svc.create_performance_profile("ag-row", "agent")
        for i in range(4):
            await perf_svc.update_performance_metrics("ag-row", {"accuracy": float(i)})
        row = db_session.exec(select(AgentPerformanceProfile).where(AgentPerformanceProfile.agent_id == "ag-row")).one()
        assert len(row.performance_history) <= performance_module._MAX_PERFORMANCE_HISTORY


class TestSpendSessionBounds:
    def _identity(self, db_session: Session, agent_id: str) -> None:
        db_session.add(AgentIdentity(agent_id=agent_id, owner_address="0x" + "22" * 20))
        db_session.commit()

    def test_list_sessions_is_limited(self, db_session: Session, monkeypatch) -> None:
        monkeypatch.setattr(spend_module, "_MAX_LISTED_SESSIONS", 3)
        self._identity(db_session, "agent-list-cap")
        svc = SpendSessionService(db_session)
        for _ in range(5):
            svc.create_session("agent-list-cap", "0x" + "22" * 20, 1000, Decimal("1"), ["wallet.execute"], None)
        rows = svc.list_sessions("agent-list-cap")
        assert len(rows) == 3

    def test_audit_log_pruned_per_agent(self, db_session: Session, monkeypatch) -> None:
        monkeypatch.setattr(spend_module, "_MAX_AUDIT_ROWS_PER_AGENT", 4)
        self._identity(db_session, "agent-audit-cap")
        svc = SpendSessionService(db_session)
        for _ in range(6):
            svc.create_session("agent-audit-cap", "0x" + "22" * 20, 1000, Decimal("1"), ["wallet.execute"], None)
        count = len(db_session.exec(select(WalletAuditLog).where(WalletAuditLog.agent_id == "agent-audit-cap")).all())
        assert count == 4

    def test_audit_prune_is_per_agent(self, db_session: Session, monkeypatch) -> None:
        monkeypatch.setattr(spend_module, "_MAX_AUDIT_ROWS_PER_AGENT", 2)
        self._identity(db_session, "agent-a1")
        self._identity(db_session, "agent-a2")
        svc = SpendSessionService(db_session)
        for agent in ("agent-a1", "agent-a2"):
            for _ in range(3):
                svc.create_session(agent, "0x" + "22" * 20, 1000, Decimal("1"), ["wallet.execute"], None)
        for agent in ("agent-a1", "agent-a2"):
            count = len(db_session.exec(select(WalletAuditLog).where(WalletAuditLog.agent_id == agent)).all())
            assert count == 2


class TestOraclePairCap:
    def test_manual_price_rejects_new_pair_past_cap(self, monkeypatch) -> None:
        monkeypatch.setattr(oracle_module, "_MAX_ORACLE_PAIRS", 2)
        feed = AggregatedPriceFeed()
        feed.set_manual_price("AAA/USD", Decimal("1"))
        feed.set_manual_price("BBB/USD", Decimal("2"))
        with pytest.raises(ValueError, match="pair cache is full"):
            feed.set_manual_price("CCC/USD", Decimal("3"))
        # Updating an existing pair is still allowed at the cap. Since #4343
        # manual sets live in _manual_overrides, not the fetch cache.
        feed.set_manual_price("AAA/USD", Decimal("9"))
        assert feed._manual_overrides["AAA/USD"].price == Decimal("9")


class TestDormantBounds:
    def test_strategy_optimizer_history_capped(self, monkeypatch) -> None:
        monkeypatch.setattr(pricing_module, "_MAX_STRATEGY_PERFORMANCE_ENTRIES", 3)
        opt = StrategyOptimizer()
        cfg = PricingStrategyConfig(
            strategy_id="strat-1",
            name="s",
            description="d",
            strategy_type=PricingStrategy.MARKET_BALANCE,
            parameters=StrategyParameters(),
        )
        for i in range(5):
            opt.optimize_strategy(cfg, {"revenue": float(i)})
        history = opt.performance_history["strat-1"]
        assert len(history) == 3
        assert [h["performance"]["revenue"] for h in history] == [2.0, 3.0, 4.0]
