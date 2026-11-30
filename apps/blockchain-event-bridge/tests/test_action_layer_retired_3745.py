"""Pins for the #3745 pin-gap respin: the retired action-handler layer must
stay retired.

The branch deletes ``action_handlers/`` and strips its wiring from
bridge.py/config.py/metrics.py. These pins fail if any of it comes back —
a revert, a partial restore, or a new handler that reintroduces the dead
trigger surface the audit row removed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parents[1]
_SRC = _APP_DIR / "src" / "blockchain_event_bridge"


def test_action_handlers_package_stays_deleted() -> None:
    assert not (_SRC / "action_handlers").exists(), "action_handlers/ package was restored"
    spec = importlib.util.find_spec("blockchain_event_bridge.action_handlers")
    assert spec is None, "blockchain_event_bridge.action_handlers is importable again"


def test_settings_has_no_action_handler_fields() -> None:
    from blockchain_event_bridge.config import Settings

    fields = Settings.model_fields
    for name in (
        "coordinator_api_url",
        "coordinator_api_key",
        "enable_agent_daemon_trigger",
        "enable_coordinator_api_trigger",
        "enable_market_trigger",
    ):
        assert name not in fields, f"retired setting {name} is back in Settings"


def test_metrics_has_no_action_counters() -> None:
    from blockchain_event_bridge import metrics

    for name in ("actions_triggered_total", "actions_failed_total", "action_execution_duration_seconds"):
        assert not hasattr(metrics, name), f"retired metric {name} is back"


def test_bridge_has_no_action_handler_wiring() -> None:
    src = (_SRC / "bridge.py").read_text()
    # Import/usage forms only — the retirement docstring legitimately names
    # the old metric in prose.
    for marker in ("action_handlers", "_notify_agent_daemon", "actions_triggered_total(", "actions_triggered_total."):
        assert marker not in src, f"bridge.py references retired action layer: {marker}"


def test_retired_test_files_stay_deleted() -> None:
    tests_dir = _APP_DIR / "tests"
    for name in ("test_action_handlers.py", "test_contract_handlers.py", "test_coordinator_api_path_ids.py"):
        assert not (tests_dir / name).exists(), f"{name} was restored"
