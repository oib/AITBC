"""#3286 — matched inter-chain trades must have an exit.

Since #2385 retired settlement (lock-escrow/settle answer 410), a ``matched``
trade could never leave that state: cancel refused it, the expiry sweep only
looked at ``pending``, and history excluded it — permanent zombies. Live
node0 held two such rows.

Fix under test:
- ``cancel_trade`` accepts ``matched`` trades with ``settlement_phase ==
  'none'`` and no ``escrow_id`` (no settlement can be in flight); rows that
  do carry an escrow keep the refusal.
- The lazy expiry sweep also retires stale ``matched``-without-settlement
  rows to ``cancelled``.
- ``match_all_pending`` is bounded to ``_MATCH_ALL_BATCH`` per call.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


@pytest.fixture
async def db_session():
    """In-memory SQLite async session with all trading tables."""
    from trading_service.domain.base import trading_metadata

    # register tables
    from trading_service.domain.inter_chain import (  # noqa: F401
        InterChainTrade,
        IslandRegistryEntry,
    )

    # register tables
    from trading_service.domain.trading import (  # noqa: F401
        TradeAgreement,
        TradeMatch,
        TradeNegotiation,
        TradeRequest,
        TradeSettlement,
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(trading_metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


async def _seed_matched(db_session: AsyncSession, **overrides):
    from trading_service.domain.inter_chain import InterChainTrade
    from trading_service.domain.base import utcnow_naive

    now = utcnow_naive()
    kwargs = {
        "trade_id": f"trade_m_{overrides.pop('suffix', 'x')}",
        "source_chain": "chain-a",
        "dest_chain": "chain-b",
        "status": "matched",
        "sender": "0xs",
        "recipient": "0xr",
        "amount": 100,
        "price": Decimal("1.5"),
        "matched_trade_id": "trade_counterpart",
        "settlement_phase": "none",
        "escrow_id": None,
        "expires_at": now + timedelta(days=7),
        "created_at": now,
        "updated_at": now,
    }
    kwargs.update(overrides)
    trade = InterChainTrade(**kwargs)
    db_session.add(trade)
    await db_session.commit()
    return trade


class TestMatchedTradeExit:
    async def test_matched_without_settlement_cancels(self, db_session):
        from trading_service.services.inter_chain_service import InterChainTradeService

        trade = await _seed_matched(db_session, suffix="cancel")
        svc = InterChainTradeService(db_session)
        result = await svc.cancel_trade(trade.trade_id)
        assert result is not None
        assert result.status == "cancelled"

    async def test_matched_with_escrow_still_refuses(self, db_session):
        """A row carrying an escrow belongs to a real settlement lifecycle —
        the local cancel must not strand it."""
        from trading_service.services.inter_chain_service import InterChainTradeService

        trade = await _seed_matched(db_session, suffix="escrow", escrow_id="esc_1")
        svc = InterChainTradeService(db_session)
        result = await svc.cancel_trade(trade.trade_id)
        assert result is not None
        assert result.status == "matched"

    async def test_matched_with_settlement_phase_still_refuses(self, db_session):
        from trading_service.services.inter_chain_service import InterChainTradeService

        trade = await _seed_matched(db_session, suffix="phase", settlement_phase="escrow_created")
        svc = InterChainTradeService(db_session)
        result = await svc.cancel_trade(trade.trade_id)
        assert result is not None
        assert result.status == "matched"

    async def test_stale_matched_without_settlement_expires(self, db_session):
        """A matched trade past expires_at flips to cancelled on the lazy
        read-path sweep — no status poll required."""
        from trading_service.domain.base import utcnow_naive
        from trading_service.services.inter_chain_service import InterChainTradeService

        trade = await _seed_matched(
            db_session,
            suffix="stale",
            expires_at=utcnow_naive() - timedelta(hours=1),
        )
        svc = InterChainTradeService(db_session)
        fetched = await svc.get_trade(trade.trade_id)
        assert fetched is not None
        assert fetched.status == "cancelled"

    async def test_stale_matched_with_escrow_survives_sweep(self, db_session):
        from trading_service.domain.base import utcnow_naive
        from trading_service.services.inter_chain_service import InterChainTradeService

        trade = await _seed_matched(
            db_session,
            suffix="staleesc",
            escrow_id="esc_2",
            expires_at=utcnow_naive() - timedelta(hours=1),
        )
        svc = InterChainTradeService(db_session)
        fetched = await svc.get_trade(trade.trade_id)
        assert fetched is not None
        assert fetched.status == "matched"


class TestMatchAllPendingBound:
    async def test_match_all_pending_is_bounded(self, db_session):
        """match_all_pending must not walk an unbounded pending set."""
        from trading_service.domain.base import utcnow_naive
        from trading_service.domain.inter_chain import InterChainTrade
        from trading_service.services.matching_engine import _MATCH_ALL_BATCH, MatchingEngine

        now = utcnow_naive()
        for i in range(_MATCH_ALL_BATCH + 5):
            db_session.add(
                InterChainTrade(
                    trade_id=f"trade_p_{i}",
                    source_chain="chain-a",
                    dest_chain="chain-b",
                    status="pending",
                    sender=f"0xs{i}",
                    recipient="0xr",
                    amount=100 + i,  # distinct terms: partial unique index
                    price=Decimal("1.5"),
                    expires_at=now + timedelta(days=7),
                    created_at=now,
                    updated_at=now,
                )
            )
        await db_session.commit()

        engine = MatchingEngine(db_session)
        results = await engine.match_all_pending()
        assert len(results) <= _MATCH_ALL_BATCH
