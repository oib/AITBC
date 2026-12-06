"""#4345: alert notification channels must not lie about delivery.

Before the fix nothing configured the email/slack/webhook channels (no
caller of ``configure_*`` outside tests, no setting, no route), yet two
default rules named ``EMAIL`` — which could never send — and
``send_notification`` logged "Notification sent via email" even when the
send had been skipped for lack of configuration.

Decision (owner): the channels stay as tested ``NotificationManager``
capability, but the defaults no longer reference channels that cannot
deliver, and ``send_notification`` reports ``skipped`` truthfully.
Wiring SMTP/Slack/webhook config into settings was rejected as
speculative feature scope — the fleet runs no mail relay or chat
webhook for this service.

Pins:
- No default rule names a channel that requires configuration.
- ``send_notification`` on an unconfigured channel returns ``skipped``
  and never logs "sent".
- A configured channel still dispatches and reports ``sent``.
- ``LOG`` is always deliverable.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from agent_app.monitoring.alerting import (
    Alert,
    AlertManager,
    AlertSeverity,
    AlertStatus,
    NotificationChannel,
)


def _alert() -> Alert:
    now = datetime.now(UTC)
    return Alert(
        alert_id="a1",
        name="test",
        description="d",
        severity=AlertSeverity.WARNING,
        status=AlertStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )


class TestDefaultRulesUseDeliverableChannels:
    def test_no_default_rule_names_unconfigured_channels(self):
        am = AlertManager()
        for rule_id, rule in am.rules.items():
            for channel in rule.notification_channels:
                assert channel == NotificationChannel.LOG, (
                    f"default rule {rule_id} names {channel.value} — no configuration surface exists for it (#4345)"
                )


class TestSkippedSendIsReported:
    def test_unconfigured_email_returns_skipped(self, caplog):
        nm = AlertManager().notification_manager
        with caplog.at_level(logging.INFO):
            result = asyncio.run(nm.send_notification(NotificationChannel.EMAIL, _alert(), "msg"))
        assert result["status"] == "skipped"
        assert result["reason"] == "not_configured"
        assert "Notification skipped via email" in caplog.text
        assert "Notification sent via email" not in caplog.text

    def test_unconfigured_slack_and_webhook_skip(self):
        nm = AlertManager().notification_manager
        for channel in (NotificationChannel.SLACK, NotificationChannel.WEBHOOK):
            result = asyncio.run(nm.send_notification(channel, _alert(), "msg"))
            assert result["status"] == "skipped"

    def test_log_channel_always_sends(self):
        nm = AlertManager().notification_manager
        result = asyncio.run(nm.send_notification(NotificationChannel.LOG, _alert(), "msg"))
        assert result["status"] == "sent"

    def test_configured_email_dispatches_and_reports_sent(self):
        nm = AlertManager().notification_manager
        nm.configure_email("smtp.invalid", 25, "u", "p", "f@x", to_email="ops@x")
        nm._send_email = lambda a, m: None  # type: ignore[method-assign]
        result = asyncio.run(nm.send_notification(NotificationChannel.EMAIL, _alert(), "msg"))
        assert result["status"] == "sent"

    def test_configured_slack_dispatches(self):
        nm = AlertManager().notification_manager
        nm.slack_config = {"webhook_url": "https://hooks.slack.com/x", "channel": "#a"}
        nm._send_slack = AsyncMock()  # type: ignore[method-assign]
        result = asyncio.run(nm.send_notification(NotificationChannel.SLACK, _alert(), "msg"))
        assert result["status"] == "sent"
        nm._send_slack.assert_awaited_once()
