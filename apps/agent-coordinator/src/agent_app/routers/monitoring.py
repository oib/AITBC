from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from aitbc.aitbc_logging import get_logger
from aitbc.auth import Permission, get_current_user, principal_has_permission
from aitbc.rate_limiting import rate_limit

from .. import state
from ..routing.agent_discovery import AgentStatus
from ..services.agent_auth import AgentPrincipal, authorize_any_principal, optional_agent
from ..monitoring.prometheus_metrics import metrics_registry, performance_monitor

logger = get_logger(__name__)
router = APIRouter()

OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]


def _system_metrics() -> dict[str, Any]:
    """Shared system snapshot for /metrics/summary and /system/status.

    #3460 fixes over the previous inline copies:
    - ``total_tasks`` sums the live priority queues. ``task_queue`` is a
      dead ``asyncio.Queue`` nothing writes, so qsize() was always 0.
    - ``active_agents`` counts ``AgentStatus.ACTIVE``. ``AgentInfo`` has no
      ``is_active`` attribute, so ``getattr(a, "is_active", True)`` counted
      every registered agent as active.
    - The registry is snapshotted before iterating: heartbeat updates
      mutate ``agents`` concurrently and can raise "dict changed size".
    """
    agents = list(state.agent_registry.agents.values()) if state.agent_registry else []
    total_tasks = 0
    if state.task_distributor is not None:
        total_tasks = sum(state.task_distributor.get_queue_sizes().values())
    return {
        "total_agents": len(agents),
        "active_agents": sum(1 for a in agents if getattr(a, "status", None) == AgentStatus.ACTIVE),
        "total_tasks": total_tasks,
        "load_balancer_strategy": state.load_balancer.strategy.value if state.load_balancer else "unknown",
    }


def _render_metric_samples(name: str, metric_data: dict[str, Any]) -> list[str]:
    """Render one metric's sample lines in Prometheus text format."""
    lines: list[str] = []
    if metric_data["type"] in ("counter", "gauge"):
        for labels, value in metric_data["values"].items():
            if labels != "_default":
                lines.append(f"{name}{{{labels}}} {value}")
            else:
                lines.append(f"{name} {value}")
    elif metric_data["type"] == "histogram":
        for key, count in metric_data["counts"].items():
            # #3846: a label-less histogram keys on "_default" — emitting it
            # inside braces produces `{_default}`, which is not valid
            # `name="value"` exposition and fails the whole scrape.
            if key == "_default":
                lines.append(f"{name}_count {count}")
            else:
                lines.append(f"{name}_count{{{key}}} {count}")
        for key, sum_val in metric_data["sums"].items():
            if key == "_default":
                lines.append(f"{name}_sum {sum_val}")
            else:
                lines.append(f"{name}_sum{{{key}}} {sum_val}")
    return lines


@router.get("/metrics")
@rate_limit(rate=1000, per=60)
def get_prometheus_metrics(
    request: Request,
    principal: OptionalAgent,
) -> Response:
    """Get metrics in Prometheus format"""
    authorize_any_principal(principal, "metrics")
    try:
        metrics = metrics_registry.get_all_metrics()
        prometheus_output: list[str] = []
        for name, metric_data in metrics.items():
            prometheus_output.append(f"# HELP {name} {metric_data['description']}")
            prometheus_output.append(f"# TYPE {name} {metric_data['type']}")
            prometheus_output.extend(_render_metric_samples(name, metric_data))
        return Response(content="\n".join(prometheus_output), media_type="text/plain")
    except Exception as e:
        logger.error("Error getting metrics: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/metrics/summary")
@rate_limit(rate=500, per=60)
def get_metrics_summary(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Get metrics summary for dashboard"""
    authorize_any_principal(principal, "metrics_summary")
    try:
        summary = performance_monitor.get_performance_summary()
        return {
            "status": "success",
            "performance": summary,
            "system": _system_metrics(),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        logger.error("Error getting metrics summary: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/metrics/health")
@rate_limit(rate=500, per=60)
def get_health_metrics(
    request: Request,
    principal: OptionalAgent,
) -> dict[str, Any]:
    """Get health metrics for monitoring"""
    authorize_any_principal(principal, "metrics_health")
    try:
        import psutil

        memory = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=None)
        performance_monitor.update_system_metrics(memory.used, cpu)
        health_metrics = {
            "memory": {
                "total": memory.total,
                "available": memory.available,
                "used": memory.used,
                "percentage": memory.percent,
            },
            "cpu": {"percentage": cpu, "count": psutil.cpu_count()},
            "uptime": performance_monitor.get_performance_summary()["uptime_seconds"],
            "timestamp": datetime.now(UTC).isoformat(),
        }
        return {"status": "success", "health": health_metrics}
    except Exception as e:
        logger.error("Error getting health metrics: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/system/status")
@rate_limit(rate=200, per=60)
def get_system_status(request: Request, current_user: Annotated[dict[str, Any], Depends(get_current_user)]) -> dict[str, Any]:
    """Get system status (protected endpoint)"""
    # #3460: authentication alone was not enough — any registered user could
    # read fleet-wide task/agent counts. Gate on SYSTEM_STATS like the other
    # operator surfaces (USER role holds SYSTEM_HEALTH but not SYSTEM_STATS).
    if not principal_has_permission(current_user, Permission.SYSTEM_STATS):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    try:
        system_metrics = _system_metrics()
        system_metrics["timestamp"] = datetime.now(UTC).isoformat()
        return {"status": "success", "system": system_metrics}
    except Exception as e:
        logger.error("Error getting system status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
