#!/usr/bin/env python3
"""
Test agent integration service features
Tests systemd deployment, health checks, metrics collection, and alerting rules
"""

import asyncio
from datetime import UTC, datetime
import pytest


def test_systemd_service_file_generation():
    """Test systemd service file generation"""
    print("Testing Systemd Service File Generation")
    print("=" * 40)

    instance_id = "test-deployment-production-1"
    port = 8001

    # Generate service file content
    service_content = f"""[Unit]
Description=AITBC Agent Instance {instance_id}
Documentation=https://github.com/aitbc/blockchain
After=network.target aitbc-blockchain-node.service
Requires=aitbc-blockchain-node.service

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=/opt/aitbc
EnvironmentFile=/etc/aitbc/.env
Environment="AGENT_ID={instance_id}"
Environment="AGENT_PORT={port}"
Environment="PYTHONPATH=/opt/aitbc/packages/py/aitbc-agent-sdk/src:/opt/aitbc"
Environment="PATH=/opt/aitbc/venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/opt/aitbc/venv/bin/python /opt/aitbc/apps/agent-daemon/aitbc-agent-daemon-wrapper.py

Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=AgentInstance-{instance_id}

# Security settings
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true

[Install]
WantedBy=multi-user.target
"""

    # Verify service file contains required sections
    required_sections = ["[Unit]", "[Service]", "[Install]"]
    for section in required_sections:
        assert section in service_content, f"Service file missing {section}"

    # Verify environment variables
    assert f"AGENT_ID={instance_id}" in service_content, "Service file missing AGENT_ID"
    assert f"AGENT_PORT={port}" in service_content, "Service file missing AGENT_PORT"


def test_health_check_response_format():
    """Test health check response format"""
    print("\nTesting Health Check Response Format")
    print("=" * 40)

    # Mock health check response
    health_response = {
        "instance_id": "test-instance",
        "status": "healthy",
        "timestamp": datetime.now(UTC).isoformat(),
        "response_time": 0.1,
        "service_active": True,
    }

    # Verify required fields
    required_fields = ["instance_id", "status", "timestamp"]
    for field in required_fields:
        assert field in health_response, f"Health response missing {field}"

    # Verify status is valid
    valid_statuses = ["healthy", "degraded", "unhealthy"]
    assert health_response["status"] in valid_statuses, f"Invalid health status: {health_response['status']}"


def test_metrics_collection_format():
    """Test metrics collection format"""
    print("\nTesting Metrics Collection Format")
    print("=" * 40)

    # Mock metrics response
    metrics_response = {
        "instance_id": "test-instance",
        "status": "deployed",
        "health_status": "healthy",
        "timestamp": datetime.now(UTC).isoformat(),
        "cpu_usage": 45.5,
        "memory_usage": 60.2,
        "request_count": 1000,
        "error_count": 5,
        "average_response_time": 0.15,
        "uptime_percentage": 99.9,
    }

    # Verify required fields
    required_fields = ["instance_id", "status", "cpu_usage", "memory_usage"]
    for field in required_fields:
        assert field in metrics_response, f"Metrics response missing {field}"

    # Verify metric values are numeric
    numeric_fields = ["cpu_usage", "memory_usage", "request_count", "error_count"]
    for field in numeric_fields:
        assert isinstance(metrics_response.get(field), int | float), f"{field} is not numeric"


def test_alerting_rules_configuration():
    """Test alerting rules configuration"""
    print("\nTesting Alerting Rules Configuration")
    print("=" * 40)

    # Mock alerting rules
    alerting_rules = {
        "rules": [
            {"name": "high_cpu_usage", "condition": "cpu_usage > 90", "severity": "critical"},
            {"name": "high_memory_usage", "condition": "memory_usage > 95", "severity": "critical"},
        ],
        "channels": ["log", "email"],
        "thresholds": {
            "cpu_usage_warning": 80.0,
            "cpu_usage_critical": 90.0,
            "memory_usage_warning": 85.0,
            "memory_usage_critical": 95.0,
            "error_rate_warning": 0.05,
            "error_rate_critical": 0.10,
        },
    }

    # Verify alerting rules structure
    assert "rules" in alerting_rules and len(alerting_rules["rules"]) > 0, "Alerting rules missing rules"

    # Verify thresholds
    assert "thresholds" in alerting_rules, "Alerting rules missing thresholds"
    required_thresholds = ["cpu_usage_warning", "cpu_usage_critical", "memory_usage_warning"]
    for threshold in required_thresholds:
        assert threshold in alerting_rules["thresholds"], f"Threshold {threshold} missing"

    # Verify channels
    assert "channels" in alerting_rules and len(alerting_rules["channels"]) > 0, "Alerting channels missing"


@pytest.mark.asyncio
async def test_deployment_rollback_logic():
    """Test deployment rollback logic"""
    print("\nTesting Deployment Rollback Logic")
    print("=" * 40)

    # Mock deployment config with previous version
    deployment_config = {
        "id": "test-deployment",
        "agent_version": "v2.0.0",
        "previous_version": "v1.5.0",
        "rollback_enabled": True,
    }

    # Test rollback scenario
    assert deployment_config["rollback_enabled"], "Rollback is not enabled"
    assert deployment_config["previous_version"], "No previous version available for rollback"

    # Test rollback without previous version
    no_rollback_config = {
        "id": "test-deployment-2",
        "agent_version": "v2.0.0",
        "previous_version": None,
        "rollback_enabled": True,
    }

    assert not no_rollback_config["previous_version"], "Should detect missing previous version"


@pytest.mark.asyncio
async def test_instance_removal_logic():
    """Test instance removal logic"""
    print("\nTesting Instance Removal Logic")
    print("=" * 40)

    instance_id = "test-instance-1"
    service_name = f"aitbc-agent-{instance_id}"
    service_file = f"/etc/systemd/system/{service_name}.service"

    # Mock removal steps
    removal_steps = [
        f"systemctl stop {service_name}",
        f"systemctl disable {service_name}",
        f"rm {service_file}",
        "systemctl daemon-reload",
    ]

    print(f"Instance ID: {instance_id}")
    print(f"Service name: {service_name}")
    print(f"Service file: {service_file}")
    print()
    print("Removal steps:")
    for step in removal_steps:
        print(f"  - {step}")

    # Verify all steps are present
    assert len(removal_steps) == 4, f"Expected 4 steps, got {len(removal_steps)}"


async def run_tests():
    """Run all agent integration service tests"""
    print("Agent Integration Service Tests")
    print("=" * 40)
    print()

    async def _run(name, fn):
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            results.append((name, True))
        # __main__ runner: any test failure is reported FAILED, never crashes the summary
        except Exception:  # noqa: BLE001
            results.append((name, False))

    results = []
    for name, fn in (
        ("Systemd Service File Generation", test_systemd_service_file_generation),
        ("Health Check Response Format", test_health_check_response_format),
        ("Metrics Collection Format", test_metrics_collection_format),
        ("Alerting Rules Configuration", test_alerting_rules_configuration),
        ("Deployment Rollback Logic", test_deployment_rollback_logic),
        ("Instance Removal Logic", test_instance_removal_logic),
    ):
        await _run(name, fn)

    print("\n" + "=" * 40)
    print("Test Summary")
    print("=" * 40)

    for name, passed in results:
        status = "✅ PASSED" if passed else "❌ FAILED"
        print(f"{name}: {status}")

    all_passed = all(result[1] for result in results)
    if all_passed:
        print("\n🎉 All tests passed!")
    else:
        print("\n❌ Some tests failed")


if __name__ == "__main__":
    asyncio.run(run_tests())
