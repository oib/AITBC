from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from aitbc.aitbc_logging import get_logger
from aitbc.auth import Permission, get_current_user, principal_has_permission
from aitbc.rate_limiting import rate_limit

from .. import state
from ..monitoring.alerting import alert_manager
from ..monitoring.prometheus_metrics import performance_monitor

logger = get_logger(__name__)
router = APIRouter()


@router.get("/alerts")
@rate_limit(rate=200, per=60)
def get_alerts(
    request: Request,
    current_user: Annotated[dict[str, Any], Depends(get_current_user)],
    status: str | None = None,
) -> dict[str, Any]:
    """Get alerts with optional status filter"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_VIEW):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        if status == "active":
            alerts = alert_manager.get_active_alerts()
        else:
            alerts = alert_manager.get_alert_history()
        return {"status": "success", "alerts": alerts, "total": len(alerts)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting alerts: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/alerts/{alert_id}/resolve")
@rate_limit(rate=50, per=60)
def resolve_alert(
    request: Request, alert_id: str, current_user: Annotated[dict[str, Any], Depends(get_current_user)]
) -> dict[str, Any]:
    """Resolve an alert"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_MANAGE):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        result = alert_manager.resolve_alert(alert_id)
        if result.get("status") == "error":
            # #3459: unknown alert id is a client error, not a 200 "error".
            raise HTTPException(status_code=404, detail=result.get("message", "Alert not found"))
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error resolving alert: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/alerts/stats")
@rate_limit(rate=200, per=60)
def get_alert_stats(request: Request, current_user: Annotated[dict[str, Any], Depends(get_current_user)]) -> dict[str, Any]:
    """Get alert statistics"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_VIEW):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        stats = alert_manager.get_alert_stats()
        return {"status": "success", "stats": stats}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting alert stats: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/alerts/rules")
@rate_limit(rate=200, per=60)
def get_alert_rules(request: Request, current_user: Annotated[dict[str, Any], Depends(get_current_user)]) -> dict[str, Any]:
    """Get alert rules"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_VIEW):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        rules = [rule.to_dict() for rule in alert_manager.rules.values()]
        return {"status": "success", "rules": rules, "total": len(rules)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting alert rules: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/sla")
@rate_limit(rate=200, per=60)
def get_sla_status(
    request: Request,
    current_user: Annotated[dict[str, Any], Depends(get_current_user)],
    sla_id: str | None = None,
) -> dict[str, Any]:
    """Get SLA status"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_VIEW):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        if sla_id:
            sla_status = alert_manager.sla_monitor.get_sla_compliance(sla_id)
            if sla_status.get("status") == "error":
                # #3459: unknown sla id is a client error, not a 200 "error".
                raise HTTPException(status_code=404, detail=sla_status.get("message", "SLA rule not found"))
        else:
            sla_status = alert_manager.sla_monitor.get_all_sla_status()
        return {"status": "success", "sla": sla_status}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting SLA status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/sla/{sla_id}/record")
@rate_limit(rate=50, per=60)
def record_sla_metric(
    request: Request, sla_id: str, value: float, current_user: Annotated[dict[str, Any], Depends(get_current_user)]
) -> dict[str, Any]:
    """Record SLA metric"""
    try:
        if not principal_has_permission(current_user, Permission.SECURITY_MANAGE):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        if sla_id not in alert_manager.sla_monitor.sla_rules:
            # #3459: record_metric silently drops unknown ids — answer 404
            # instead of claiming a value was recorded.
            raise HTTPException(status_code=404, detail=f"SLA rule not found: {sla_id}")
        alert_manager.sla_monitor.record_metric(sla_id, value)
        return {
            "status": "success",
            "message": f"SLA metric recorded for {sla_id}",
            "value": value,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error recording SLA metric: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/system/health")
@rate_limit(rate=200, per=60)
def get_system_health(request: Request, current_user: Annotated[dict[str, Any], Depends(get_current_user)]) -> dict[str, Any]:
    """Get comprehensive system status"""
    try:
        if not principal_has_permission(current_user, Permission.SYSTEM_HEALTH):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        performance = performance_monitor.get_performance_summary()
        alerts = alert_manager.get_active_alerts()
        sla_status = alert_manager.sla_monitor.get_all_sla_status()
        import psutil

        memory = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=None)
        status = {
            "overall": "healthy" if len(alerts) == 0 else "degraded",
            "performance": performance,
            "alerts": {
                "active_count": len(alerts),
                "critical_count": len([a for a in alerts if a.get("severity") == "critical"]),
                "warning_count": len([a for a in alerts if a.get("severity") == "warning"]),
            },
            "sla": {
                "overall_compliance": sla_status.get("overall_compliance", 100.0),
                "total_slas": sla_status.get("total_slas", 0),
            },
            "system": {"memory_usage": memory.percent, "cpu_usage": cpu, "uptime": performance["uptime_seconds"]},
            "services": {
                "agent_coordinator": "running",
                "agent_registry": "running" if state.agent_registry else "stopped",
                "load_balancer": "running" if state.load_balancer else "stopped",
                "task_distributor": "running" if state.task_distributor else "stopped",
            },
            "timestamp": datetime.now(UTC).isoformat(),
        }
        return status
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting system status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
