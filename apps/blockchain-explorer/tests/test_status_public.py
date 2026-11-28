"""Tests for the sanitized public status endpoint (#3130 HUB2-ALERTS-1).

The public projection must never carry alertnames, hostnames, instance
labels, or journal detail — only severity + public category + since.
"""

import json

import pytest
from fastapi.testclient import TestClient

import routers.status_public as status_public
from main import app


@pytest.fixture
def client():
    return TestClient(app)


def _patch_inputs(monkeypatch, head=None, alerts=None, consensus=None):
    async def fake_head(chain_id):
        return head if head is not None else {"height": 1234, "timestamp": "2026-11-28T12:00:00Z"}

    async def fake_consensus(chain_id):
        return (
            consensus
            if consensus is not None
            else {"available": True, "mode": "MultiValidatorPoA", "active_validators": 4, "total_validators": 4}
        )

    async def fake_alerts():
        return alerts

    monkeypatch.setattr(status_public, "get_chain_head", fake_head)
    monkeypatch.setattr(status_public, "_consensus_status", fake_consensus)
    monkeypatch.setattr(status_public, "api_alerts", fake_alerts)


def _alerts_payload(firing, prometheus_ok=True):
    return {
        "prometheus_ok": prometheus_ok,
        "source": "prometheus" if prometheus_ok else "event_log",
        "firing": firing,
        "pending": [],
        "watcher": {"present": True, "stale": False},
        "log_available": True,
        "checked_at": 1,
    }


def _firing(alertname, severity="critical", node="node-internal-7", active_at="2026-11-28T11:00:00Z"):
    return {
        "alertname": alertname,
        "severity": severity,
        "active_at": active_at,
        "labels": {"alertname": alertname, "instance": "198.51.100.136:9100", "node": node},
        "summary": f"internal detail for {alertname} on {node}",
    }


class TestPublicIncidents:
    def test_incidents_carry_only_severity_category_since(self, client, monkeypatch):
        _patch_inputs(
            monkeypatch,
            alerts=_alerts_payload([_firing("BlockProposalDown")]),
        )
        resp = client.get("/api/status/public")
        assert resp.status_code == 200
        body = resp.json()
        assert body["incidents_state"] == "live"
        assert body["incidents"] == [{"severity": "critical", "category": "block production", "since": "2026-11-28T11:00:00Z"}]
        # No internal detail anywhere in the payload.
        raw = json.dumps(body)
        assert "BlockProposalDown" not in raw
        assert "node-internal-7" not in raw
        assert "198.51.100.136" not in raw
        assert "alertname" not in raw
        assert "instance" not in raw
        assert "summary" not in raw

    def test_categories_cover_known_alert_families(self):
        cases = {
            "SyncImportPhaseSlow": "block production",
            "RpcErrorsSpiking": "API availability",
            "BridgePayoutStuck": "bridge",
            "MarketplaceOrderFailing": "marketplace",
            "WalletBalanceMismatch": "payments",
            "GpuProviderDown": "compute services",
            "DiskSpaceLow": "node resources",
            "ConsensusBelowQuorum": "validator network",
            "PrometheusTargetDown": "monitoring",
        }
        for name, expected in cases.items():
            assert status_public._public_category(name) == expected, name

    def test_unknown_alertname_falls_back_to_generic_category(self):
        assert status_public._public_category("ZebraCrossingDetected") == "network service"
        assert status_public._public_category(None) == "network service"

    def test_same_category_severity_dedupes_keeping_earliest(self):
        firing = [
            _firing("BlockProposalDown", active_at="2026-11-28T12:00:00Z"),
            _firing("SyncImportPhaseSlow", severity="warning", active_at="2026-11-28T10:00:00Z"),
            _firing("RpcErrorsSpiking", severity="warning", active_at="2026-11-28T09:00:00Z"),
        ]
        rows = status_public._public_incidents(firing)
        # Two block-production rows? No — critical+warning are distinct keys;
        # the two warning rows (block production via SyncImport, API via Rpc)
        # stay separate. Check dedupe on identical key instead:
        dup = status_public._public_incidents(
            [
                _firing("BlockProposalDown", active_at="2026-11-28T12:00:00Z"),
                _firing("BlockProposalStalled", active_at="2026-11-28T10:00:00Z"),
            ]
        )
        assert len(dup) == 1
        assert dup[0]["since"] == "2026-11-28T10:00:00Z"
        # And the mixed-severity set keeps both severities.
        assert len(rows) == 3

    def test_event_log_fallback_marks_last_known(self, client, monkeypatch):
        _patch_inputs(monkeypatch, alerts=_alerts_payload([_firing("RpcErrorsSpiking")], prometheus_ok=False))
        body = client.get("/api/status/public").json()
        assert body["incidents_state"] == "last_known"
        assert body["incidents"][0]["category"] == "API availability"

    def test_no_alerts_payload_marks_unavailable(self, client, monkeypatch):
        _patch_inputs(monkeypatch, alerts=None)
        body = client.get("/api/status/public").json()
        assert body["incidents_state"] == "unavailable"
        assert body["incidents"] == []


class TestPublicStatusShape:
    def test_head_and_consensus_fields(self, client, monkeypatch):
        _patch_inputs(
            monkeypatch,
            head={"height": 4321, "timestamp": "2026-11-28T12:30:00Z"},
            consensus={
                "available": True,
                "mode": "MultiValidatorPoA",
                "active_validators": 3,
                "total_validators": 4,
                "below_quorum": False,
            },
            alerts=_alerts_payload([]),
        )
        body = client.get("/api/status/public").json()
        assert body["network"]["head"]["height"] == 4321
        assert body["network"]["head"]["available"] is True
        assert body["consensus"]["active_validators"] == 3
        assert body["consensus"]["total_validators"] == 4
        assert body["incidents"] == []
        assert body["incidents_state"] == "live"

    def test_consensus_unavailable_is_explicit(self, client, monkeypatch):
        _patch_inputs(monkeypatch, consensus={"available": False}, alerts=_alerts_payload([]))
        body = client.get("/api/status/public").json()
        assert body["consensus"] == {"available": False}

    def test_head_failure_is_explicit(self, client, monkeypatch):
        async def fail_head(chain_id):
            raise RuntimeError("rpc down")

        _patch_inputs(monkeypatch, alerts=_alerts_payload([]))
        monkeypatch.setattr(status_public, "get_chain_head", fail_head)
        body = client.get("/api/status/public").json()
        assert body["network"]["head"]["available"] is False
