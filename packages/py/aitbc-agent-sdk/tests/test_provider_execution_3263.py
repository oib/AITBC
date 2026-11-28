"""#3263: ComputeProvider.accept_job must run a real executor hook, free
capacity on failure, and keep finished jobs for metrics — the old code
slept 5 s, hard-coded quality 0.95, credited earnings, and dropped completed
jobs so get_performance_metrics always read zero."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aitbc_agent.compute_provider import ComputeProvider


def _provider(job_executor=None, max_jobs: int = 1) -> ComputeProvider:
    provider = ComputeProvider.create_provider(
        name="p",
        capabilities={"compute_type": "inference", "max_concurrent_jobs": max_jobs},
        pricing_model={},
        job_executor=job_executor,
    )
    provider.send_message = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return provider


def _request(job_id: str = "j1") -> dict[str, Any]:
    return {
        "job_id": job_id,
        "consumer_id": "c1",
        "estimated_hours": 2,
        "agreed_price": "10",
    }


async def _settle(provider: ComputeProvider) -> None:
    if provider._background_tasks:
        await asyncio.gather(*provider._background_tasks)


class TestAcceptJobExecution:
    async def test_executor_result_completes_job_and_pays_actual_duration(self) -> None:
        async def executor(req: dict[str, Any]) -> dict[str, Any]:
            return {"duration_seconds": 3600, "quality_score": 0.9}

        provider = _provider(executor)
        assert await provider.accept_job(_request()) is True
        await _settle(provider)

        assert provider.active_jobs == []
        assert len(provider.job_history) == 1
        job = provider.job_history[0]
        assert job.status == "completed"
        assert job.quality_score == 0.9
        # 10 AITBC/h * 1 h actual = 10
        assert provider.earnings == Decimal("10")
        provider.send_message.assert_awaited_once()
        notice = provider.send_message.await_args.args[1]
        assert notice == "job_completion"

    async def test_executor_failure_frees_capacity_and_records_history(self) -> None:
        calls = 0

        async def executor(req: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            return {"duration_seconds": 60, "quality_score": 0.5}

        provider = _provider(executor, max_jobs=1)
        assert await provider.accept_job(_request("bad")) is True
        await _settle(provider)

        # Failed job left active_jobs — capacity is free again.
        assert provider.active_jobs == []
        assert provider.job_history[0].status == "failed"
        assert provider.earnings == Decimal("0")

        # A second accept is not blocked by the corpse.
        assert await provider.accept_job(_request("good")) is True
        await _settle(provider)
        assert provider.job_history[-1].status == "completed"
        assert calls == 2

    async def test_no_executor_fails_honestly_without_earnings(self) -> None:
        provider = _provider(None)
        assert await provider.accept_job(_request()) is True
        await _settle(provider)

        assert provider.active_jobs == []
        assert provider.job_history[0].status == "failed"
        assert provider.earnings == Decimal("0")

    async def test_metrics_reflect_history_not_active_jobs(self) -> None:
        async def executor(req: dict[str, Any]) -> dict[str, Any]:
            return {"duration_seconds": 1800, "quality_score": 0.8}

        provider = _provider(executor)
        await provider.accept_job(_request())
        await _settle(provider)

        metrics = await provider.get_performance_metrics()
        assert metrics["completed_jobs"] == 1
        assert metrics["failed_jobs"] == 0
        assert metrics["active_jobs"] == 0
        assert metrics["quality_score"] == pytest.approx(0.8)
        assert metrics["average_job_duration"] == pytest.approx(1800)
        assert metrics["total_earnings"] == "5.0"  # 10/h * 0.5 h
