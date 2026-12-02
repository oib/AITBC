from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MatchRequest, MatchResult
from ..storage.redis_keys import RedisKeys

# Bound on the match-requests Redis list. Nothing in the repo consumes it
# today, so without a cap every create_request(enqueue=True) grows it
# forever (#1531). Keep the newest entries — a FIFO consumer pops from the
# head, so trimming the tail would silently drop pending work.
_MATCH_REQUESTS_MAX = 10_000


class MatchRepository:
    """Handles match request logging, result persistence, and Redis fan-out."""

    def __init__(self, session: AsyncSession, redis: Redis) -> None:
        self._session = session
        self._redis = redis

    async def create_request(
        self,
        *,
        job_id: str,
        requirements: dict[str, Any],
        hints: dict[str, Any] | None = None,
        top_k: int = 1,
        enqueue: bool = True,
    ) -> MatchRequest:
        request = MatchRequest(
            job_id=job_id,
            requirements=requirements,
            hints=hints or {},
            top_k=top_k,
            created_at=dt.datetime.now(dt.UTC),
        )
        self._session.add(request)
        await self._session.flush()
        await self._session.commit()

        if enqueue:
            await self._enqueue_request(request)
        return request

    async def create_request_with_results(
        self,
        *,
        job_id: str,
        requirements: dict[str, Any],
        hints: dict[str, Any] | None = None,
        top_k: int = 1,
        candidates: Sequence[dict[str, Any]],
    ) -> MatchRequest:
        """#3218: request + result rows in ONE commit.

        The /v1/match route validates requirements and selects candidates
        before calling this, so a failure can no longer burn job_id behind
        a committed MatchRequest — and a crash mid-write cannot leave a
        request row whose replay path returns candidates but writes no
        MatchResult rows."""
        request = MatchRequest(
            job_id=job_id,
            requirements=requirements,
            hints=hints or {},
            top_k=top_k,
            created_at=dt.datetime.now(dt.UTC),
        )
        self._session.add(request)
        await self._session.flush()
        results = self._build_results(request.id, candidates)
        for result in results:
            self._session.add(result)
        await self._session.commit()

        await self._enqueue_request(request)
        await self._publish_results(request, results)
        return request

    async def _enqueue_request(self, request: MatchRequest) -> None:
        # MEM-POOLHUB-MATCH-BOUNDS-1 (#3897): nothing consumes this list —
        # it is a notification queue, and the full request row (requirements,
        # hints, top_k) already lives in Postgres keyed by request_id. Enqueue
        # only the bounded identity fields so an entry is ~100 bytes instead
        # of an unbounded JSONB echo; the 10k-entry trim then bounds the list
        # to ~1MB total rather than 10k x arbitrary-size payloads.
        payload = {
            "request_id": str(request.id),
            "job_id": request.job_id,
            "top_k": request.top_k,
        }
        key = RedisKeys.match_requests()
        await self._redis.rpush(key, json.dumps(payload))
        # rpush appends at the tail; keep the newest _MATCH_REQUESTS_MAX
        # entries and drop the oldest from the head.
        await self._redis.ltrim(key, -_MATCH_REQUESTS_MAX, -1)

    def _build_results(self, request_id: UUID, candidates: Sequence[dict[str, Any]]) -> list[MatchResult]:
        created_at = dt.datetime.now(dt.UTC)
        results: list[MatchResult] = []
        for candidate in candidates:
            result = MatchResult(
                request_id=request_id,
                miner_id=str(candidate.get("miner_id")),
                score=float(candidate.get("score", 0.0)),
                explain=candidate.get("explain"),
                eta_ms=candidate.get("eta_ms"),
                price=candidate.get("price"),
                created_at=created_at,
            )
            results.append(result)
        return results

    async def _publish_results(self, request: MatchRequest, results: list[MatchResult]) -> None:
        redis_key = RedisKeys.match_results(request.job_id)
        await self._redis.delete(redis_key)
        if results:
            payloads = [json.dumps(self._result_payload(result)) for result in results]
            await self._redis.rpush(redis_key, *payloads)
            await self._redis.expire(redis_key, 300)
            channel = RedisKeys.match_results_channel(request.job_id)
            for payload in payloads:
                await self._redis.publish(channel, payload)

    async def add_results(
        self,
        *,
        request_id: UUID,
        candidates: Sequence[dict[str, Any]],
        publish: bool = True,
    ) -> list[MatchResult]:
        results = self._build_results(request_id, candidates)
        for result in results:
            self._session.add(result)
        await self._session.flush()
        await self._session.commit()

        if publish:
            request = await self._session.get(MatchRequest, request_id)
            if request:
                await self._publish_results(request, results)
        return results

    async def get_request_by_job_id(self, job_id: str) -> MatchRequest | None:
        """Latest match request for a job — the idempotency lookup (#1553)."""
        stmt: Select[tuple[MatchRequest]] = (
            select(MatchRequest).where(MatchRequest.job_id == job_id).order_by(MatchRequest.created_at.desc()).limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalars().first()

    async def get_request(self, request_id: UUID) -> MatchRequest | None:
        return await self._session.get(MatchRequest, request_id)

    async def list_recent_requests(self, limit: int = 20) -> list[MatchRequest]:
        stmt: Select[tuple[MatchRequest]] = select(MatchRequest).order_by(MatchRequest.created_at.desc()).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_results_for_job(self, job_id: str, limit: int = 10) -> list[MatchResult]:
        stmt: Select[tuple[MatchResult]] = (
            select(MatchResult)
            .join(MatchRequest)
            .where(MatchRequest.job_id == job_id)
            .order_by(MatchResult.created_at.desc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    def _result_payload(self, result: MatchResult) -> dict[str, Any]:
        return {
            "request_id": str(result.request_id),
            "miner_id": result.miner_id,
            "score": result.score,
            "explain": result.explain,
            "eta_ms": result.eta_ms,
            # str(Decimal): price is Numeric(20,8); a bare Decimal makes the
            # json.dumps below raise TypeError AFTER the match rows committed
            # — /v1/match answered 500 on success (#1394/#1635).
            "price": str(result.price) if result.price is not None else None,
            "created_at": result.created_at.isoformat() if result.created_at else None,
        }
