"""Edge metrics service for Edge API Service"""

from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlmodel import delete, select

from ..schemas.metrics import EdgeMetrics
from ..storage import get_session

# Upper bound for list_metrics so a caller cannot turn the endpoint into an
# unbounded table scan; `limit <= 0` is clamped to 1 rather than treated as
# "no limit".
MAX_LIST_LIMIT = 1000


class MetricsService:
    """Service for edge metrics operations"""

    async def record_metrics(self, gpu_id: str, metrics: dict[str, Any]) -> dict[str, Any]:
        """Record edge metrics"""
        async with get_session() as session:
            for attempt in range(3):
                metric_id = f"metric_{uuid4().hex}"
                metric = EdgeMetrics(metric_id=metric_id, gpu_id=gpu_id, metrics_data=metrics)
                session.add(metric)
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    if attempt == 2:
                        raise
                else:
                    return {"success": True, "metric_id": metric_id, "message": f"Metrics {metric_id} recorded"}
            raise RuntimeError("unreachable")

    async def get_metrics(self, metric_id: str) -> dict[str, Any] | None:
        """Get metric details"""
        async with get_session() as session:
            result = await session.execute(select(EdgeMetrics).where(EdgeMetrics.metric_id == metric_id))
            metric = result.scalar_one_or_none()

            if metric:
                return {
                    "metric_id": metric.metric_id,
                    "gpu_id": metric.gpu_id,
                    "metrics_data": metric.metrics_data,
                    "created_at": metric.created_at.isoformat() if metric.created_at else None,
                    "extra_data": metric.extra_data,
                }
            return None

    async def list_metrics(self, gpu_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List metrics, optionally filtered by gpu_id"""
        bounded_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        async with get_session() as session:
            query = select(EdgeMetrics)

            if gpu_id:
                query = query.where(EdgeMetrics.gpu_id == gpu_id)

            query = query.order_by(EdgeMetrics.created_at.desc()).limit(bounded_limit)  # type: ignore

            result = await session.execute(query)
            metrics = result.scalars().all()

            return [
                {
                    "metric_id": metric.metric_id,
                    "gpu_id": metric.gpu_id,
                    "metrics_data": metric.metrics_data,
                    "created_at": metric.created_at.isoformat() if metric.created_at else None,
                }
                for metric in metrics
            ]

    async def delete_metrics(self, metric_id: str) -> bool:
        """Delete metric"""
        async with get_session() as session:
            stmt = delete(EdgeMetrics).where(EdgeMetrics.metric_id == metric_id)  # type: ignore[arg-type]
            result = await session.execute(stmt)
            await session.commit()
            return bool(result.rowcount > 0)  # type: ignore[attr-defined]
