"""#3459: the alerting/SLA subsystem must be live and honest.

Before the fix ``evaluate_rules`` had no caller, no SLA rule existed, the
default memory/cpu thresholds were on a 0-1 scale while the metrics feed is
0-100, the email channel ran blocking smtplib on the event loop, and the
routes answered 200 ``{"status": "error"}``/``"recorded"`` for values they
dropped.

Pins:
- ``AlertManager.evaluate_cycle`` feeds real metrics into rules AND the
  default SLA rules, so ``/v1/sla`` reports live compliance.
- Default memory/cpu rule thresholds are on the 0-100 scale.
- EMAIL notifications run ``_send_email`` off the event-loop thread.
- Unknown sla/alert ids answer 404, not 200-with-error-body.
- Lifespan registers the evaluation loop.
"""

from __future__ import annotations

import inspect
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_app.lifespan as lifespan_mod
import agent_app.state as state_mod
from agent_app.monitoring.alerting import (
    Alert,
    AlertManager,
    AlertSeverity,
    AlertStatus,
    NotificationChannel,
    NotificationManager,
)
from agent_app.routers import alerts as alerts_router


class TestEvaluateCycleFeedsSla:
    def test_cycle_records_sla_metrics_and_reports_compliance(self):
        am = AlertManager()
        # error_rate 20% > 5% target, latency 3000ms > 2000ms, memory 95% > 90%
        am.evaluate_cycle({"error_rate": 0.20, "avg_response_time": 3.0, "memory_usage_percent": 95.0})
        status = am.sla_monitor.get_all_sla_status()
        assert status["total_slas"] == 3
        assert status["overall_compliance"] < 100.0
        assert status["sla_status"]["api_error_rate_sla"]["violations_count"] == 1

    def test_cycle_with_healthy_metrics_stays_compliant(self):
        am = AlertManager()
        am.evaluate_cycle({"error_rate": 0.001, "avg_response_time": 0.1, "memory_usage_percent": 40.0})
        status = am.sla_monitor.get_all_sla_status()
        assert status["overall_compliance"] == 100.0


class TestThresholdScale:
    def test_memory_and_cpu_thresholds_are_percent_scale(self):
        am = AlertManager()
        assert am.rules["memory_usage_high"].threshold == 85.0
        assert am.rules["cpu_usage_high"].threshold == 80.0

    def test_mid_scale_memory_does_not_fire(self):
        """0-100 feed: 50% memory is healthy — a 0-1 threshold would fire."""
        am = AlertManager()
        am.active_conditions["memory_usage_high"] = datetime.now(UTC) - timedelta(minutes=10)
        am.evaluate_rules({"memory_usage_percent": 50.0})
        assert "High Memory Usage" not in [a["name"] for a in am.get_active_alerts()]

    def test_high_scale_memory_fires(self):
        am = AlertManager()
        am.active_conditions["memory_usage_high"] = datetime.now(UTC) - timedelta(minutes=10)
        am.evaluate_rules({"memory_usage_percent": 90.0})
        assert any(a["name"] == "High Memory Usage" for a in am.get_active_alerts())


class TestLowAgentCountFloor:
    def test_two_active_agents_is_steady_state_not_critical(self):
        am = AlertManager()
        am.active_conditions["agent_count_low"] = datetime.now(UTC) - timedelta(minutes=10)
        am.evaluate_rules({"active_agents": 2})
        assert "Low Agent Count" not in [a["name"] for a in am.get_active_alerts()]

    def test_one_active_agent_still_fires_critical(self):
        am = AlertManager()
        am.active_conditions["agent_count_low"] = datetime.now(UTC) - timedelta(minutes=10)
        am.evaluate_rules({"active_agents": 1})
        alert = next(a for a in am.get_active_alerts() if a["name"] == "Low Agent Count")
        assert alert["severity"] == "critical"


class TestEmailNonBlocking:
    def test_send_email_runs_off_loop_thread(self):
        nm = NotificationManager()
        nm.configure_email("smtp.invalid", 25, "u", "p", "f@x", to_email="ops@x")
        seen = {}

        def fake_send(alert, message):
            seen["thread"] = threading.current_thread()
            seen["to"] = nm.email_config.get("to_email")

        nm._send_email = fake_send  # type: ignore[method-assign]
        alert = Alert(
            alert_id="a1",
            name="n",
            description="d",
            severity=AlertSeverity.WARNING,
            status=AlertStatus.ACTIVE,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        import asyncio

        main_thread = threading.current_thread()
        asyncio.run(nm.send_notification(NotificationChannel.EMAIL, alert, "msg"))
        assert seen["thread"] is not main_thread
        assert seen["to"] == "ops@x"


@pytest.fixture
def alerts_client():
    from aitbc.auth import Role, permission_manager
    from aitbc.auth.jwt import create_access_token

    permission_manager.assign_role("alert-admin-3459", Role.ADMIN)
    token = create_access_token(user_id="alert-admin-3459", role=Role.ADMIN.value)
    app = FastAPI()
    app.include_router(alerts_router.router)
    return TestClient(app), {"Authorization": f"Bearer {token}"}


class TestHonestStatusCodes:
    def test_record_unknown_sla_is_404(self, alerts_client):
        client, headers = alerts_client
        response = client.post("/sla/no-such-sla/record?value=1.0", headers=headers)
        assert response.status_code == 404

    def test_record_known_sla_is_200(self, alerts_client):
        client, headers = alerts_client
        response = client.post("/sla/api_error_rate_sla/record?value=1.0", headers=headers)
        assert response.status_code == 200

    def test_get_unknown_sla_is_404(self, alerts_client):
        client, headers = alerts_client
        response = client.get("/sla", params={"sla_id": "no-such-sla"}, headers=headers)
        assert response.status_code == 404

    def test_get_known_sla_is_200(self, alerts_client):
        client, headers = alerts_client
        response = client.get("/sla", params={"sla_id": "api_error_rate_sla"}, headers=headers)
        assert response.status_code == 200
        assert response.json()["sla"]["sla_id"] == "api_error_rate_sla"

    def test_resolve_unknown_alert_is_404(self, alerts_client):
        client, headers = alerts_client
        response = client.post("/alerts/no-such-alert/resolve", headers=headers)
        assert response.status_code == 404

    def test_get_sla_lists_default_rules(self, alerts_client):
        client, headers = alerts_client
        response = client.get("/sla", headers=headers)
        assert response.status_code == 200
        assert response.json()["sla"]["total_slas"] == 3


class TestLifespanWiring:
    def test_eval_loop_registered_and_config_knob_exists(self):
        src = inspect.getsource(lifespan_mod)
        assert "evaluate_alert_rules" in src
        assert "agent_alert_eval_seconds" in src
        assert "alert_rule_evaluator" in src

    def test_collect_metrics_shape(self, monkeypatch):
        monkeypatch.setattr(state_mod, "agent_registry", MagicMock(agents={"a": 1, "b": 2}))
        metrics = lifespan_mod._collect_alert_metrics()
        for key in ("error_rate", "avg_response_time", "active_agents", "memory_usage_percent", "cpu_usage_percent"):
            assert key in metrics
        assert metrics["active_agents"] == 2
