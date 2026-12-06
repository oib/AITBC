"""
Alerting System for AITBC Agent Coordinator
Implements comprehensive alerting with multiple channels and SLA monitoring
"""

import asyncio
import json
import logging
import smtplib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.network.url_safety import validate_outbound_url

try:
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    EMAIL_AVAILABLE = True
except ImportError:
    EMAIL_AVAILABLE = False

import httpx

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    httpx.HTTPError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)


class AlertSeverity(Enum):
    """Alert severity levels"""

    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"
    DEBUG = "debug"


class AlertStatus(Enum):
    """Alert status"""

    ACTIVE = "active"
    RESOLVED = "resolved"
    SUPPRESSED = "suppressed"


class NotificationChannel(Enum):
    """Notification channels"""

    EMAIL = "email"
    SLACK = "slack"
    WEBHOOK = "webhook"
    LOG = "log"


@dataclass
class Alert:
    """Alert definition"""

    alert_id: str
    name: str
    description: str
    severity: AlertSeverity
    status: AlertStatus
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)
    source: str = "aitbc-agent-coordinator"

    def to_dict(self) -> dict[str, Any]:
        """Convert alert to dictionary"""
        return {
            "alert_id": self.alert_id,
            "name": self.name,
            "description": self.description,
            "severity": self.severity.value,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "labels": self.labels,
            "annotations": self.annotations,
            "source": self.source,
        }


@dataclass
class AlertRule:
    """Alert rule definition"""

    rule_id: str
    name: str
    description: str
    severity: AlertSeverity
    condition: str
    threshold: float
    duration: timedelta
    enabled: bool = True
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)
    notification_channels: list[NotificationChannel] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert rule to dictionary"""
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "description": self.description,
            "severity": self.severity.value,
            "condition": self.condition,
            "threshold": self.threshold,
            "duration_seconds": self.duration.total_seconds(),
            "enabled": self.enabled,
            "labels": self.labels,
            "annotations": self.annotations,
            "notification_channels": [ch.value for ch in self.notification_channels],
        }


_VIOLATION_REPORT_WINDOW = timedelta(hours=24)


class SLAMonitor:
    """SLA monitoring and compliance tracking"""

    def __init__(self) -> None:
        self.sla_rules: dict[str, Any] = {}
        self.sla_metrics: dict[str, Any] = {}
        self.violations: dict[str, Any] = {}
        # #4344: hard cap on retained violation entries per SLA — the list
        # was append-only, so a long-lived process grew it without bound.
        self.max_sla_violations = 1000

    def add_sla_rule(self, sla_id: str, name: str, target: float, window: timedelta, metric: str) -> None:
        """Add SLA rule"""
        self.sla_rules[sla_id] = {"name": name, "target": target, "window": window, "metric": metric}
        self.sla_metrics[sla_id] = []
        self.violations[sla_id] = []

    def record_metric(self, sla_id: str, value: float, timestamp: datetime | None = None) -> None:
        """Record SLA metric value"""
        if sla_id not in self.sla_rules:
            return
        if timestamp is None:
            timestamp = datetime.now(UTC)
        rule = self.sla_rules[sla_id]
        is_violation = value > rule["target"]
        if is_violation:
            self.violations[sla_id].append({"timestamp": timestamp, "value": value, "target": rule["target"]})
            self._trim_violations(sla_id, timestamp)
        self.sla_metrics[sla_id].append({"timestamp": timestamp, "value": value, "violation": is_violation})
        cutoff = timestamp - rule["window"]
        self.sla_metrics[sla_id] = [m for m in self.sla_metrics[sla_id] if m["timestamp"] > cutoff]

    def _trim_violations(self, sla_id: str, timestamp: datetime) -> None:
        """Bound retained violations (#4344).

        Keeps entries inside the SLA window floored at the 24h reporting
        horizon ``get_sla_compliance`` reads, then hard-caps the count —
        the list was append-only and grew without bound in a long-lived
        process.
        """
        rule = self.sla_rules[sla_id]
        horizon = max(rule["window"], _VIOLATION_REPORT_WINDOW)
        cutoff = timestamp - horizon
        kept = [v for v in self.violations[sla_id] if v["timestamp"] > cutoff]
        if len(kept) > self.max_sla_violations:
            kept = kept[-self.max_sla_violations :]
        self.violations[sla_id] = kept

    def get_sla_compliance(self, sla_id: str) -> dict[str, Any]:
        """Get SLA compliance status"""
        if sla_id not in self.sla_rules:
            return {"status": "error", "message": "SLA rule not found"}
        rule = self.sla_rules[sla_id]
        metrics = self.sla_metrics[sla_id]
        if not metrics:
            return {
                "status": "success",
                "sla_id": sla_id,
                "name": rule["name"],
                "target": rule["target"],
                "compliance_percentage": 100.0,
                "total_measurements": 0,
                "violations_count": 0,
                "recent_violations": [],
            }
        total_measurements = len(metrics)
        violations_count = sum(1 for m in metrics if m["violation"])
        compliance_percentage = (total_measurements - violations_count) / total_measurements * 100
        recent_violations = [v for v in self.violations[sla_id] if v["timestamp"] > datetime.now(UTC) - timedelta(hours=24)]
        return {
            "status": "success",
            "sla_id": sla_id,
            "name": rule["name"],
            "target": rule["target"],
            "compliance_percentage": compliance_percentage,
            "total_measurements": total_measurements,
            "violations_count": violations_count,
            "recent_violations": recent_violations,
        }

    def get_all_sla_status(self) -> dict[str, Any]:
        """Get status of all SLAs"""
        status = {}
        for sla_id in self.sla_rules:
            status[sla_id] = self.get_sla_compliance(sla_id)
        return {
            "status": "success",
            "total_slas": len(self.sla_rules),
            "sla_status": status,
            "overall_compliance": self._calculate_overall_compliance(),
        }

    def _calculate_overall_compliance(self) -> float:
        """Calculate overall SLA compliance"""
        if not self.sla_metrics:
            return 100.0
        total_measurements = 0
        total_violations = 0
        for _sla_id, metrics in self.sla_metrics.items():
            total_measurements += len(metrics)
            total_violations += sum(1 for m in metrics if m["violation"])
        if total_measurements == 0:
            return 100.0
        return (total_measurements - total_violations) / total_measurements * 100


class NotificationManager:
    """Manages notifications across different channels"""

    def __init__(self) -> None:
        self.email_config: dict[str, Any] = {}
        self.slack_config: dict[str, Any] = {}
        self.webhook_configs: dict[str, Any] = {}

    def configure_email(
        self, smtp_server: str, smtp_port: int, username: str, password: str, from_email: str, to_email: str = ""
    ) -> Any:
        """Configure email notifications"""
        self.email_config = {
            "smtp_server": smtp_server,
            "smtp_port": smtp_port,
            "username": username,
            "password": password,
            "from_email": from_email,
            "to_email": to_email,
        }

    def configure_slack(self, webhook_url: str, channel: str) -> Any:
        """Configure Slack notifications.

        Raises ValueError if the URL is not http(s) to a public host —
        alerting POSTs alert payloads there (#1577)."""
        validate_outbound_url(webhook_url)
        self.slack_config = {"webhook_url": webhook_url, "channel": channel}

    def add_webhook(self, name: str, url: str, headers: dict[str, str] | None = None) -> Any:
        """Add webhook configuration.

        Raises ValueError if the URL is not http(s) to a public host —
        alerting POSTs alert payloads (and caller-supplied headers) there
        (#1577)."""
        validate_outbound_url(url)
        self.webhook_configs[name] = {"url": url, "headers": headers or {}}

    def _channel_configured(self, channel: NotificationChannel) -> bool:
        """True when the channel can actually deliver (#4345)."""
        if channel == NotificationChannel.EMAIL:
            return bool(self.email_config)
        if channel == NotificationChannel.SLACK:
            return bool(self.slack_config)
        if channel == NotificationChannel.WEBHOOK:
            return bool(self.webhook_configs)
        return True  # LOG always delivers to the journal

    async def send_notification(self, channel: NotificationChannel, alert: Alert, message: str) -> Any:
        """Send notification through specified channel.

        Returns a status dict; an unconfigured channel is reported
        ``skipped`` — never logged as sent (#4345)."""
        if not self._channel_configured(channel):
            logger.info(
                "Notification skipped via %s for alert %s (channel not configured)",
                channel.value,
                alert.alert_id,
            )
            return {"status": "skipped", "channel": channel.value, "reason": "not_configured"}
        try:
            if channel == NotificationChannel.EMAIL:
                # #3459: smtplib is blocking — keep it off the event loop.
                await asyncio.to_thread(self._send_email, alert, message)
            elif channel == NotificationChannel.SLACK:
                await self._send_slack(alert, message)
            elif channel == NotificationChannel.WEBHOOK:
                await self._send_webhook(alert, message)
            elif channel == NotificationChannel.LOG:
                self._send_log(alert, message)
            logger.info("Notification sent via %s for alert %s", channel.value, alert.alert_id)
            return {"status": "sent", "channel": channel.value}
        except _OPS_ERRORS as e:
            logger.error("Failed to send notification via %s: %s", channel.value, e)
            return {"status": "error", "channel": channel.value, "error": str(e)}

    def _send_email(self, alert: Alert, message: str) -> None:
        """Send email notification"""
        if not EMAIL_AVAILABLE:
            logger.warning("Email functionality not available")
            return
        if not self.email_config:
            logger.warning("Email not configured")
            return
        try:
            msg = MIMEMultipart()
            msg["From"] = self.email_config["from_email"]
            msg["To"] = self.email_config.get("to_email") or "admin@aitbc.local"
            msg["Subject"] = f"[{alert.severity.value.upper()}] {alert.name}"
            body = (
                f"\nAlert: {alert.name}\n"
                f"Severity: {alert.severity.value}\n"
                f"Status: {alert.status.value}\n"
                f"Description: {alert.description}\n"
                f"Created: {alert.created_at}\n"
                f"Source: {alert.source}\n\n"
                f"{message}\n\n"
                f"Labels: {json.dumps(alert.labels, indent=2)}\n"
                f"Annotations: {json.dumps(alert.annotations, indent=2)}\n"
                "            "
            )
            msg.attach(MIMEText(body, "plain"))
            server = smtplib.SMTP(self.email_config["smtp_server"], self.email_config["smtp_port"])
            server.starttls()
            server.login(self.email_config["username"], self.email_config["password"])
            server.send_message(msg)
            server.quit()
        except _OPS_ERRORS as e:
            logger.error("Failed to send email: %s", e)

    async def _send_slack(self, alert: Alert, message: str) -> None:
        """Send Slack notification"""
        if not self.slack_config:
            logger.warning("Slack not configured")
            return
        try:
            color = {
                AlertSeverity.CRITICAL: "danger",
                AlertSeverity.WARNING: "warning",
                AlertSeverity.INFO: "good",
                AlertSeverity.DEBUG: "gray",
            }.get(alert.severity, "gray")
            payload = {
                "channel": self.slack_config["channel"],
                "username": "AITBC Alert Manager",
                "icon_emoji": ":warning:",
                "attachments": [
                    {
                        "color": color,
                        "title": alert.name,
                        "text": alert.description,
                        "fields": [
                            {"title": "Severity", "value": alert.severity.value, "short": True},
                            {"title": "Status", "value": alert.status.value, "short": True},
                            {"title": "Source", "value": alert.source, "short": True},
                            {"title": "Created", "value": alert.created_at.strftime("%Y-%m-%d %H:%M:%S"), "short": True},
                        ],
                        "footer": "AITBC Agent Coordinator",
                        "ts": int(alert.created_at.timestamp()),
                    }
                ],
            }
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(self.slack_config["webhook_url"], json=payload)
                response.raise_for_status()
        except _OPS_ERRORS as e:
            logger.error("Failed to send Slack notification: %s", e)

    async def _send_webhook(self, alert: Alert, message: str) -> None:
        """Send webhook notification"""
        webhook_configs = self.webhook_configs
        for name, config in webhook_configs.items():
            try:
                payload = {"alert": alert.to_dict(), "message": message, "timestamp": datetime.now(UTC).isoformat()}
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(config["url"], json=payload, headers=config["headers"])
                    response.raise_for_status()
            except _OPS_ERRORS as e:
                logger.error("Failed to send webhook to %s: %s", name, e)

    def _send_log(self, alert: Alert, message: str) -> None:
        """Send log notification"""
        log_level = {
            AlertSeverity.CRITICAL: logging.CRITICAL,
            AlertSeverity.WARNING: logging.WARNING,
            AlertSeverity.INFO: logging.INFO,
            AlertSeverity.DEBUG: logging.DEBUG,
        }.get(alert.severity, logging.INFO)
        logger.log(log_level, "ALERT [%s] %s: %s - %s", alert.severity.value.upper(), alert.name, alert.description, message)


class AlertManager:
    """Main alert management system"""

    def __init__(self) -> None:
        self.alerts: dict[str, Any] = {}
        # #3830: bound on retained terminal (resolved/suppressed) alerts.
        # ACTIVE alerts are kept unconditionally — they are deduped per
        # rule and represent live state — while resolved history is
        # windowed to the most recent ``max_resolved_alerts`` so the dict
        # (and every full-dict scan in _find_similar_active_alert /
        # get_alert_history / get_alert_stats) stays O(active + bound)
        # instead of O(alerts-ever).
        self.max_resolved_alerts = 500
        self.rules: dict[str, Any] = {}
        self.notification_manager = NotificationManager()
        self.sla_monitor = SLAMonitor()
        self.active_conditions: dict[str, Any] = {}
        self._initialize_default_rules()
        self._initialize_default_slas()

    def _initialize_default_rules(self) -> None:
        """Initialize default alert rules"""
        default_rules = [
            AlertRule(
                rule_id="high_error_rate",
                name="High Error Rate",
                description="Error rate exceeds threshold",
                severity=AlertSeverity.WARNING,
                condition="error_rate > threshold",
                threshold=0.05,
                duration=timedelta(minutes=5),
                labels={"component": "api"},
                annotations={"runbook_url": "https://docs.aitbc.local/runbooks/error_rate"},
                notification_channels=[NotificationChannel.LOG],
            ),
            AlertRule(
                rule_id="high_response_time",
                name="High Response Time",
                description="Response time exceeds threshold",
                severity=AlertSeverity.WARNING,
                condition="response_time > threshold",
                threshold=2.0,
                duration=timedelta(minutes=3),
                labels={"component": "api"},
                notification_channels=[NotificationChannel.LOG],
            ),
            AlertRule(
                rule_id="agent_count_low",
                name="Low Agent Count",
                description="Number of active agents is below threshold",
                severity=AlertSeverity.CRITICAL,
                condition="agent_count < threshold",
                threshold=3,
                duration=timedelta(minutes=2),
                labels={"component": "agents"},
                notification_channels=[NotificationChannel.LOG],
            ),
            AlertRule(
                rule_id="memory_usage_high",
                name="High Memory Usage",
                description="Memory usage exceeds threshold",
                severity=AlertSeverity.WARNING,
                condition="memory_usage > threshold",
                # #3459: metrics feed psutil percentages (0-100), not fractions.
                threshold=85.0,
                duration=timedelta(minutes=5),
                labels={"component": "system"},
                notification_channels=[NotificationChannel.LOG],
            ),
            AlertRule(
                rule_id="cpu_usage_high",
                name="High CPU Usage",
                description="CPU usage exceeds threshold",
                severity=AlertSeverity.WARNING,
                condition="cpu_usage > threshold",
                # #3459: metrics feed psutil percentages (0-100), not fractions.
                threshold=80.0,
                duration=timedelta(minutes=5),
                labels={"component": "system"},
                notification_channels=[NotificationChannel.LOG],
            ),
        ]
        for rule in default_rules:
            self.rules[rule.rule_id] = rule

    def _initialize_default_slas(self) -> None:
        """#3459: real SLA rules fed by the evaluation loop's metrics.

        ``record_metric`` counts a violation when ``value > target`` — every
        feed below is a "lower is better" measure in the unit named, so the
        targets read as ceilings.
        """
        self.sla_monitor.add_sla_rule("api_error_rate_sla", "API error rate <= 5%", 5.0, timedelta(hours=1), "error_rate_pct")
        self.sla_monitor.add_sla_rule(
            "api_latency_sla", "API mean latency <= 2000ms", 2000.0, timedelta(hours=1), "latency_ms"
        )
        self.sla_monitor.add_sla_rule("system_memory_sla", "Memory usage <= 90%", 90.0, timedelta(hours=1), "memory_pct")
        self._sla_feeds = {
            "api_error_rate_sla": lambda m: float(m.get("error_rate", 0.0)) * 100.0,
            "api_latency_sla": lambda m: float(m.get("avg_response_time", 0.0)) * 1000.0,
            "system_memory_sla": lambda m: float(m.get("memory_usage_percent", 0.0)),
        }

    def evaluate_cycle(self, metrics: dict[str, Any]) -> None:
        """One evaluation period: alert rules plus the SLA metric feeds (#3459).

        The lifespan loop calls this with real collected metrics — it is
        what makes ``/v1/alerts`` and ``/v1/sla`` report live data instead of
        structural empties.
        """
        self.evaluate_rules(metrics)
        for sla_id, feed in self._sla_feeds.items():
            try:
                self.sla_monitor.record_metric(sla_id, feed(metrics))
            except _OPS_ERRORS as e:
                logger.error("Error recording SLA metric %s: %s", sla_id, e)

    def add_rule(self, rule: AlertRule) -> None:
        """Add alert rule"""
        self.rules[rule.rule_id] = rule

    def remove_rule(self, rule_id: str) -> None:
        """Remove alert rule"""
        if rule_id in self.rules:
            del self.rules[rule_id]
        if rule_id in self.active_conditions:
            del self.active_conditions[rule_id]

    def evaluate_rules(self, metrics: dict[str, Any]) -> None:
        """Evaluate all alert rules against current metrics"""
        for rule_id, rule in self.rules.items():
            if not rule.enabled:
                continue
            try:
                condition_met = self._evaluate_condition(rule.condition, metrics, rule.threshold)
                current_time = datetime.now(UTC)
                if condition_met:
                    if rule_id not in self.active_conditions:
                        self.active_conditions[rule_id] = current_time
                    elif current_time - self.active_conditions[rule_id] >= rule.duration:
                        self._trigger_alert(rule, metrics)
                        self.active_conditions[rule_id] = current_time
                elif rule_id in self.active_conditions:
                    del self.active_conditions[rule_id]
            except _OPS_ERRORS as e:
                logger.error("Error evaluating rule %s: %s", rule_id, e)

    def _evaluate_condition(self, condition: str, metrics: dict[str, Any], threshold: float) -> bool:
        """Evaluate alert condition"""
        if "error_rate" in condition:
            error_rate: float = metrics.get("error_rate", 0)
            return bool(error_rate > threshold)
        elif "response_time" in condition:
            response_time: float = metrics.get("avg_response_time", 0)
            return bool(response_time > threshold)
        elif "agent_count" in condition:
            agent_count: float = metrics.get("active_agents", 0)
            return bool(agent_count < threshold)
        elif "memory_usage" in condition:
            memory_usage: float = metrics.get("memory_usage_percent", 0)
            return bool(memory_usage > threshold)
        elif "cpu_usage" in condition:
            cpu_usage: float = metrics.get("cpu_usage_percent", 0)
            return bool(cpu_usage > threshold)
        return False

    def _trigger_alert(self, rule: AlertRule, metrics: dict[str, Any]) -> Any:
        """Trigger an alert"""
        alert_id = f"{rule.rule_id}_{int(datetime.now(UTC).timestamp())}"
        existing_alert = self._find_similar_active_alert(rule)
        if existing_alert:
            return
        alert = Alert(
            alert_id=alert_id,
            name=rule.name,
            description=rule.description,
            severity=rule.severity,
            status=AlertStatus.ACTIVE,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            labels=rule.labels.copy(),
            annotations=rule.annotations.copy(),
        )
        alert.annotations.update(
            {
                "error_rate": str(metrics.get("error_rate", "N/A")),
                "response_time": str(metrics.get("avg_response_time", "N/A")),
                "agent_count": str(metrics.get("active_agents", "N/A")),
                "memory_usage": str(metrics.get("memory_usage_percent", "N/A")),
                "cpu_usage": str(metrics.get("cpu_usage_percent", "N/A")),
            }
        )
        self.alerts[alert_id] = alert
        self._evict_terminal_alerts()
        message = self._generate_alert_message(alert, metrics)
        for channel in rule.notification_channels:
            create_task_with_logging(
                self.notification_manager.send_notification(channel, alert, message), name="send_notification"
            )

    def _find_similar_active_alert(self, rule: AlertRule) -> Alert | None:
        """Find similar active alert"""
        result: Alert | None = None
        for alert in self.alerts.values():
            if alert.status == AlertStatus.ACTIVE and alert.name == rule.name:
                labels_equal = alert.labels == rule.labels
                if bool(labels_equal):
                    result = alert
                    break
        return result

    def _generate_alert_message(self, alert: Alert, metrics: dict[str, Any]) -> str:
        """Generate alert message"""
        message_parts = [f"Alert triggered for {alert.name}", "Current metrics:"]
        for key, value in metrics.items():
            if isinstance(value, int | float):
                message_parts.append(f"  {key}: {value:.2f}")
        return "\n".join(message_parts)

    def resolve_alert(self, alert_id: str) -> dict[str, Any]:
        """Resolve an alert"""
        if alert_id not in self.alerts:
            return {"status": "error", "message": "Alert not found"}
        alert = self.alerts[alert_id]
        alert.status = AlertStatus.RESOLVED
        alert.resolved_at = datetime.now(UTC)
        alert.updated_at = datetime.now(UTC)
        self._evict_terminal_alerts()
        return {"status": "success", "alert": alert.to_dict()}

    def _evict_terminal_alerts(self) -> None:
        """Drop the oldest terminal alerts beyond ``max_resolved_alerts`` (#3830).

        Called from the alert mutation points (``_trigger_alert`` /
        ``resolve_alert``). Eviction order is resolution time (falling
        back to ``updated_at``/``created_at`` for alerts inserted
        directly in a terminal state), oldest first; ACTIVE alerts are
        never evicted.
        """
        terminal = [a for a in self.alerts.values() if a.status != AlertStatus.ACTIVE]
        excess = len(terminal) - self.max_resolved_alerts
        if excess <= 0:
            return
        terminal.sort(key=lambda a: (a.resolved_at or a.updated_at or a.created_at, a.alert_id))
        for alert in terminal[:excess]:
            self.alerts.pop(alert.alert_id, None)

    def get_active_alerts(self) -> list[dict[str, Any]]:
        """Get all active alerts"""
        return [alert.to_dict() for alert in self.alerts.values() if alert.status == AlertStatus.ACTIVE]

    def get_alert_history(self, limit: int = 100) -> list[dict[str, Any]]:
        """Get alert history"""
        sorted_alerts = sorted(self.alerts.values(), key=lambda a: a.created_at, reverse=True)
        return [alert.to_dict() for alert in sorted_alerts[:limit]]

    def get_alert_stats(self) -> dict[str, Any]:
        """Get alert statistics"""
        total_alerts = len(self.alerts)
        active_alerts = len([a for a in self.alerts.values() if a.status == AlertStatus.ACTIVE])
        severity_counts = {}
        for severity in AlertSeverity:
            severity_counts[severity.value] = len([a for a in self.alerts.values() if a.severity == severity])
        return {
            "total_alerts": total_alerts,
            "active_alerts": active_alerts,
            "severity_breakdown": severity_counts,
            "total_rules": len(self.rules),
            "enabled_rules": len([r for r in self.rules.values() if r.enabled]),
        }


alert_manager = AlertManager()
