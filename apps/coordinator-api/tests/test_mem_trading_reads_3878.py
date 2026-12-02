"""Regression pins for #3878 (MEM-TRADING-READS-1).

``GET /v1/trading/agents/{id}/summary`` materialized every
TradeRequest/TradeMatch/TradeNegotiation/TradeAgreement row for the agent —
~14 JSON blob columns per row, ~40-200MiB transient at 10k lifetime requests —
and computed len()/sum()/avg() in Python. ``GET /v1/trading/analytics`` let the
caller pick an unbounded date window and then pulled every matching row of
three JSON-bearing tables (plus every ``preferred_regions`` blob) into Python.

The pins assert (a) the summary's SQL never names a JSON column, (b) the
analytics window is capped at 366 days, (c) the timing averages and regional
histogram still return the same values, computed in SQL.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlmodel import Session

from aitbc.auth import create_access_token

from coordinator_api.contexts.trading.domain.trading import (
    NegotiationStatus,
    SettlementType,
    TradeAgreement,
    TradeMatch,
    TradeNegotiation,
    TradeRequest,
    TradeSettlement,
    TradeStatus,
    TradeType,
)
from coordinator_api.contexts.trading.services.trading_market.trading import P2PTradingProtocol

AGENT = "agent-mem3878"
OTHER_AGENT = "agent-mem3878-other"

# JSON blob columns across the four summary tables (+ settlements for the
# analytics path). None may appear in a trading-table statement issued by
# the summary endpoint.
_JSON_COLUMNS = (
    "requirements|specifications|constraints|budget_range|preferred_terms|"
    "preferred_regions|excluded_regions|tags|trading_meta_data|"
    "seller_offer|proposed_terms|initial_terms|match_factors|interaction_history|"
    "current_terms|final_terms|price_range|service_level_agreements|delivery_terms|"
    "payment_terms|negotiation_history|ai_recommendations|"
    "agreed_terms|service_level_agreement|payment_schedule|delivery_timeline|"
    "performance_metrics|quality_standards|terms_and_conditions|"
    "compliance_requirements|dispute_resolution|agreement_document|attachments|"
    "escrow_release_conditions|milestone_payments|completed_milestones|"
    "dispute_details|resolution_details|settlement_data|audit_trail"
)
_JSON_REF = re.compile(rf"\b(?:{_JSON_COLUMNS})\b")


def _capture_statements(engine) -> tuple[list[str], object]:
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    return statements, _capture


def _trading_statements(statements: list[str]) -> list[str]:
    return [s for s in statements if re.search(r"\btrade_(requests|matches|negotiations|agreements|settlements)\b", s)]


def _seed_request(request_id: str, agent_id: str, created_at: datetime, regions: list[str] | None = None) -> TradeRequest:
    return TradeRequest(
        request_id=request_id,
        buyer_agent_id=agent_id,
        trade_type=TradeType.COMPUTE_RESOURCES,
        title="t",
        requirements={"gpu": "a100"},
        budget_range={"min": "1", "max": "9"},
        specifications={"mem": 80},
        preferred_regions=regions or [],
        created_at=created_at,
    )


def _seed_match(match_id: str, request_id: str, agent_id: str, score: float, created_at: datetime) -> TradeMatch:
    return TradeMatch(
        match_id=match_id,
        request_id=request_id,
        buyer_agent_id=agent_id,
        seller_agent_id="agent-seller-1",
        match_score=score,
        confidence_level=0.9,
        price_compatibility=90.0,
        specification_compatibility=85.0,
        timing_compatibility=80.0,
        reputation_compatibility=95.0,
        geographic_compatibility=70.0,
        seller_offer={"price": "40", "blob": "x" * 512},
        proposed_terms={"price": "40"},
        status=TradeStatus.MATCHING,
        created_at=created_at,
    )


def _seed_negotiation(
    negotiation_id: str,
    match_id: str,
    agent_id: str,
    created_at: datetime,
    completed_at: datetime | None,
) -> TradeNegotiation:
    return TradeNegotiation(
        negotiation_id=negotiation_id,
        match_id=match_id,
        buyer_agent_id=agent_id,
        seller_agent_id="agent-seller-1",
        status=NegotiationStatus.ACCEPTED if completed_at else NegotiationStatus.ACTIVE,
        current_terms={"price": "40"},
        negotiation_history=[{"round": 1}],
        created_at=created_at,
        completed_at=completed_at,
    )


def _seed_agreement(
    agreement_id: str,
    negotiation_id: str,
    agent_id: str,
    total_price: str,
    created_at: datetime,
) -> TradeAgreement:
    return TradeAgreement(
        agreement_id=agreement_id,
        negotiation_id=negotiation_id,
        buyer_agent_id=agent_id,
        seller_agent_id="agent-seller-1",
        trade_type=TradeType.COMPUTE_RESOURCES,
        title="deal",
        agreed_terms={"price": total_price},
        total_price=Decimal(total_price),
        settlement_type=SettlementType.ESCROW,
        status=TradeStatus.COMPLETED,
        created_at=created_at,
    )


def _seed_settlement(
    settlement_id: str,
    agreement_id: str,
    agent_id: str,
    initiated_at: datetime,
    completed_at: datetime | None,
) -> TradeSettlement:
    return TradeSettlement(
        settlement_id=settlement_id,
        agreement_id=agreement_id,
        buyer_agent_id=agent_id,
        seller_agent_id="agent-seller-1",
        settlement_type=SettlementType.ESCROW,
        total_amount=Decimal("10"),
        settlement_data={"note": "x" * 256},
        initiated_at=initiated_at,
        completed_at=completed_at,
    )


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


class TestTradingSummarySqlAggregates:
    def test_summary_values_match_row_math(self, db_session: Session) -> None:
        now = datetime.now(UTC)
        recent = _naive(now - timedelta(days=1))
        old = _naive(now - timedelta(days=60))
        db_session.add(_seed_request("req-mem-a", AGENT, recent))
        db_session.add(_seed_request("req-mem-b", AGENT, old))
        db_session.add(_seed_request("req-mem-c", OTHER_AGENT, recent))
        db_session.add(_seed_match("match-mem-1", "req-mem-a", AGENT, 80.0, recent))
        db_session.add(_seed_match("match-mem-2", "req-mem-b", AGENT, 60.0, old))
        db_session.add(_seed_negotiation("neg-mem-1", "match-mem-1", AGENT, recent, recent + timedelta(seconds=120)))
        db_session.add(_seed_agreement("agree-mem-1", "neg-mem-1", AGENT, "100.50", recent))
        db_session.commit()
        db_session.expunge_all()

        summary = P2PTradingProtocol(db_session).get_trading_summary(AGENT)

        assert summary["agent_id"] == AGENT
        assert summary["trade_requests"] == 2
        assert summary["trade_matches"] == 2
        assert summary["negotiations"] == 1
        assert summary["agreements"] == 1
        assert summary["success_rate"] == pytest.approx(0.5)
        assert summary["average_match_score"] == pytest.approx(70.0)
        assert summary["total_trade_volume"] == Decimal("100.50")
        assert summary["recent_activity"] == {
            "requests_last_30d": 1,
            "matches_last_30d": 1,
            "agreements_last_30d": 1,
        }

    def test_summary_empty_agent(self, db_session: Session) -> None:
        summary = P2PTradingProtocol(db_session).get_trading_summary("agent-ghost-3878")
        assert summary["trade_requests"] == 0
        assert summary["success_rate"] == 0.0
        assert summary["average_match_score"] == 0.0
        assert summary["total_trade_volume"] == Decimal("0")

    def test_summary_sql_never_selects_json_columns(self, db_session, db_engine) -> None:
        """The summary's four aggregate queries must not name a JSON column."""
        db_session.add(_seed_request("req-pin-a", AGENT, _naive(datetime.now(UTC))))
        db_session.add(_seed_match("match-pin-1", "req-pin-a", AGENT, 50.0, _naive(datetime.now(UTC))))
        db_session.commit()
        db_session.expunge_all()

        statements, capture = _capture_statements(db_engine)
        event.listen(db_engine, "before_cursor_execute", capture)
        try:
            P2PTradingProtocol(db_session).get_trading_summary(AGENT)
        finally:
            event.remove(db_engine, "before_cursor_execute", capture)

        trading = _trading_statements(statements)
        # count/sum/avg aggregates — at least the four summary queries.
        assert len(trading) >= 4, trading
        for stmt in trading:
            assert not _JSON_REF.search(stmt), stmt


class TestTradingAnalyticsBounds:
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token('client-1', 'client')}"}

    def test_wide_window_is_422(self, client) -> None:
        resp = client.get(
            "/v1/trading/analytics",
            params={"start_date": "2020-01-01T00:00:00", "end_date": "2026-01-01T00:00:00"},
            headers=self._headers(),
        )
        assert resp.status_code == 422

    def test_window_over_366_days_is_422_but_366_ok(self, client) -> None:
        ok = client.get(
            "/v1/trading/analytics",
            params={"start_date": "2025-01-01T00:00:00", "end_date": "2026-01-02T00:00:00"},
            headers=self._headers(),
        )
        assert ok.status_code == 200, ok.text
        bad = client.get(
            "/v1/trading/analytics",
            params={"start_date": "2025-01-01T00:00:00", "end_date": "2026-01-03T00:00:00"},
            headers=self._headers(),
        )
        assert bad.status_code == 422

    def test_default_window_still_200(self, client) -> None:
        resp = client.get("/v1/trading/analytics", headers=self._headers())
        assert resp.status_code == 200


class TestTradingAnalyticsSqlAggregates:
    def test_analytics_values_and_no_blob_columns(self, client, db_session, db_engine) -> None:
        t0 = datetime(2026, 1, 10, 12, 0, 0)
        db_session.add(_seed_request("req-an-1", AGENT, t0, regions=["us-east", "eu-west"]))
        db_session.add(_seed_request("req-an-2", AGENT, t0 + timedelta(seconds=30), regions=["us-east"]))
        db_session.add(_seed_match("match-an-1", "req-an-1", AGENT, 90.0, t0 + timedelta(seconds=60)))
        db_session.add(_seed_match("match-an-2", "req-an-2", AGENT, 70.0, t0 + timedelta(seconds=90)))
        db_session.add(
            _seed_negotiation("neg-an-1", "match-an-1", AGENT, t0 + timedelta(hours=1), t0 + timedelta(hours=1, seconds=120))
        )
        db_session.add(_seed_agreement("agree-an-1", "neg-an-1", AGENT, "55.25", t0 + timedelta(hours=2)))
        db_session.add(
            _seed_settlement("settle-an-1", "agree-an-1", AGENT, t0 + timedelta(hours=3), t0 + timedelta(hours=3, seconds=30))
        )
        db_session.add(_seed_settlement("settle-an-2", "agree-an-1", AGENT, t0 + timedelta(hours=4), None))
        db_session.commit()
        db_session.expunge_all()

        headers = {"Authorization": f"Bearer {create_access_token('client-1', 'client')}"}
        statements, capture = _capture_statements(db_engine)
        event.listen(db_engine, "before_cursor_execute", capture)
        try:
            resp = client.get(
                "/v1/trading/analytics",
                params={"start_date": "2026-01-01T00:00:00", "end_date": "2026-01-31T00:00:00"},
                headers=headers,
            )
        finally:
            event.remove(db_engine, "before_cursor_execute", capture)
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # Matching time: earliest match per request — req-an-1: 60s,
        # req-an-2: 60s (match-an-2 at +90s minus request at +30s).
        assert body["average_matching_time"] == pytest.approx(60.0, abs=0.5)
        # Negotiation: completed_at - created_at = 120s.
        assert body["average_negotiation_time"] == pytest.approx(120.0, abs=0.5)
        # Settlement: only the completed row counts (30s); the open one is skipped.
        assert body["average_settlement_time"] == pytest.approx(30.0, abs=0.5)
        # Regional histogram un-nests preferred_regions in SQL.
        assert body["regional_distribution"] == {"us-east": 2, "eu-west": 1}
        assert body["total_trades"] == 1
        assert Decimal(str(body["total_trade_volume"])) == Decimal("55.25")

        # No trading-table statement may drag a JSON blob column across —
        # preferred_regions is the single allowed exception (it feeds the
        # SQL-side json_each unnest, bounded by the window).
        trading = _trading_statements(statements)
        assert trading, "expected trading-table statements"
        for stmt in trading:
            stripped = stmt.replace("preferred_regions", "")
            assert not _JSON_REF.search(stripped), stmt
        region_selects = [s for s in trading if "preferred_regions" in s]
        assert len(region_selects) == 1, region_selects
