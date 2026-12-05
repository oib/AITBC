"""Monitoring Service for system health and metrics."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from aitbc.aitbc_logging import configure_logging, get_logger

configure_logging(level="INFO", service_name="monitoring", to_file=True)
logger = get_logger(__name__)

# Dashboard/metrics/health handlers degrade to an error payload instead of
# raising: httpx transport failures plus the data-shape errors aggregating
# service responses can raise.
_OPS_ERRORS = (
    httpx.HTTPError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    ArithmeticError,
    TimeoutError,
)

app = FastAPI(title="AITBC Monitoring Service", description="System health and metrics monitoring service", version="1.0.0")

# Service endpoints configuration
SERVICES = {
    "gpu": {
        "name": "GPU Service",
        "port": 8101,
        "url": "http://localhost:8101",
        "description": "GPU market and miner operations",
    },
    "market": {
        "name": "Market Service",
        "port": 8102,
        "url": "http://localhost:8102",
        "description": "Market transactions",
    },
    "trading": {
        "name": "Trading Service",
        "port": 8104,
        "url": "http://localhost:8104",
        "description": "Trading and explorer operations",
    },
    "governance": {
        "name": "Governance Service",
        "port": 8105,
        "url": "http://localhost:8105",
        "description": "Governance transactions",
    },
    "ai": {
        "name": "AI Service",
        "port": 8005,
        "url": "http://localhost:8005",
        "description": "AI job operations",
    },
}


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "healthy", "service": "monitoring-service"}


@app.get("/")
async def root():
    """Root endpoint."""
    return {"service": "AITBC Monitoring Service", "version": "1.0.0", "status": "operational"}


@app.get("/dashboard")
async def monitoring_dashboard() -> dict[str, Any]:
    """
    Unified monitoring dashboard for all services
    """
    try:
        # Collect health data from all services
        health_data = await collect_all_health_data()

        # Calculate overall metrics
        overall_metrics = calculate_overall_metrics(health_data)

        dashboard_data = {
            "timestamp": datetime.now(UTC).isoformat(),
            "overall_status": overall_metrics["overall_status"],
            "services": health_data,
            "metrics": overall_metrics,
            "summary": {
                "total_services": len(SERVICES),
                "healthy_services": len([s for s in health_data.values() if s.get("status") == "healthy"]),
                "degraded_services": len([s for s in health_data.values() if s.get("status") == "degraded"]),
                "unhealthy_services": len([s for s in health_data.values() if s.get("status") == "unhealthy"]),
                "last_updated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
            },
        }

        logger.info("Monitoring dashboard data collected successfully")
        return dashboard_data

    except _OPS_ERRORS as e:
        logger.error("Failed to generate monitoring dashboard: %s", e)
        return JSONResponse(
            status_code=503,
            content={
                "error": "Failed to generate dashboard",
                "timestamp": datetime.now(UTC).isoformat(),
                "services": SERVICES,
                "overall_status": "error",
                "summary": {
                    "total_services": len(SERVICES),
                    "healthy_services": 0,
                    "degraded_services": 0,
                    "unhealthy_services": len(SERVICES),
                    "last_updated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
                },
            },
        )


@app.get("/dashboard/summary")
async def services_summary() -> dict[str, Any]:
    """
    Quick summary of all services status
    """
    try:
        health_data = await collect_all_health_data()

        summary = {"timestamp": datetime.now(UTC).isoformat(), "services": {}}

        for service_id, service_info in SERVICES.items():
            health = health_data.get(service_id, {})
            summary["services"][service_id] = {
                "name": service_info["name"],
                "port": service_info["port"],
                "status": health.get("status", "unknown"),
                "description": service_info["description"],
                "last_check": health.get("last_check"),
            }

        return summary

    except _OPS_ERRORS as e:
        logger.error("Failed to generate services summary: %s", e)
        return JSONResponse(
            status_code=503,
            content={"error": "Failed to generate summary", "timestamp": datetime.now(UTC).isoformat()},
        )


def _collect_system_metrics() -> dict[str, Any]:
    """Blocking psutil collection — callers must not run this on the event loop.

    AUDIT-MO-METRICS-BLOCKS-EVENT-LOOP-1 (#4102): ``cpu_percent(interval=1)``
    sleeps a full second; called directly from the async handler it froze the
    whole event loop — ``/health`` answered late and N concurrent requests
    stacked N seconds of stall. Run via ``asyncio.to_thread``.
    """
    import psutil

    # System metrics
    cpu_percent = psutil.cpu_percent(interval=1)
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage("/")

    # Network metrics
    network = psutil.net_io_counters()

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "system": {
            "cpu_percent": cpu_percent,
            "cpu_count": psutil.cpu_count(),
            "memory_percent": memory.percent,
            "memory_total_gb": round(memory.total / (1024**3), 2),
            "memory_available_gb": round(memory.available / (1024**3), 2),
            "disk_percent": disk.percent,
            "disk_total_gb": round(disk.total / (1024**3), 2),
            "disk_free_gb": round(disk.free / (1024**3), 2),
        },
        "network": {
            "bytes_sent": network.bytes_sent,
            "bytes_recv": network.bytes_recv,
            "packets_sent": network.packets_sent,
            "packets_recv": network.packets_recv,
        },
        "services": {
            "total_services": len(SERVICES),
            "service_names": list(SERVICES.keys()),
        },
    }


@app.get("/dashboard/metrics")
async def system_metrics() -> dict[str, Any]:
    """
    System-wide performance metrics
    """
    try:
        return await asyncio.to_thread(_collect_system_metrics)

    except _OPS_ERRORS as e:
        logger.error("Failed to collect system metrics: %s", e)
        return JSONResponse(
            status_code=503,
            content={"error": "Failed to collect metrics", "timestamp": datetime.now(UTC).isoformat()},
        )


async def collect_all_health_data() -> dict[str, Any]:
    """Collect health data from all services"""
    health_data = {}

    tasks = []
    for service_id, service_info in SERVICES.items():
        task = check_service_health(service_id, service_info)
        tasks.append(task)

    results = await asyncio.gather(*tasks, return_exceptions=True)

    for i, (service_id, _service_info) in enumerate(SERVICES.items()):
        result = results[i]
        if isinstance(result, Exception):
            health_data[service_id] = {
                "status": "unhealthy",
                "error": str(result),
                "last_check": datetime.now(UTC).isoformat(),
            }
        else:
            health_data[service_id] = result

    return health_data


async def check_service_health(service_name: str, service_config: dict[str, Any]) -> dict[str, Any]:
    """
    Check health status of a specific service
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            health_url = f"{service_config['url']}/health"
            start = datetime.now(UTC)
            response = await client.get(health_url)
            elapsed_ms = round((datetime.now(UTC) - start).total_seconds() * 1000, 1)
            healthy = 200 <= response.status_code < 300
            return {
                "status": "healthy" if healthy else "unhealthy",
                "http_status": response.status_code,
                "response_time_ms": elapsed_ms,
                "last_check": datetime.now(UTC).isoformat(),
                "details": response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else None,
            }
    except _OPS_ERRORS as e:
        logger.warning("Service %s health check failed: %s", service_name, e)
        return {
            "status": "unhealthy",
            "error": str(e),
            "last_check": datetime.now(UTC).isoformat(),
        }


def calculate_overall_metrics(health_data: dict[str, Any]) -> dict[str, Any]:
    """Calculate overall system metrics from health data"""

    status_counts = {"healthy": 0, "degraded": 0, "unhealthy": 0, "unknown": 0}

    for service_health in health_data.values():
        status = service_health.get("status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1

    # Determine overall status
    if status_counts["unhealthy"] > 0:
        overall_status = "unhealthy"
    elif status_counts["degraded"] > 0:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    return {
        "overall_status": overall_status,
        "status_counts": status_counts,
        "health_percentage": (status_counts["healthy"] / len(health_data)) * 100 if health_data else 0,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("BIND_HOST", "127.0.0.1"), port=8107)
