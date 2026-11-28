"""Pins for #3290 — trading dead config knobs and unused modules.

Eleven-plus ``trading_service.config.Settings`` fields had zero readers
(``bind_host``/``bind_port`` with a 0.0.0.0 default, ``offer_sync_enabled``/
``interval``, ``offer_subscription_enabled``, ``matching_enabled``,
``execution_timeout``, ``island_registry_sync_interval``, …),
``ChainDiscoveryService.sync_island_registry`` had no caller and no sync
loop exists, and ``clients/bridge.py BridgeClient`` was unused. The fix
deletes them; these pins keep them deleted and keep the live knobs.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "apps" / "trading" / "src" / "trading_service"
CONFIG = SRC / "config.py"

DEAD_FIELDS = [
    "bind_host",
    "bind_port",
    "bridge_rpc_url",
    "execution_timeout",
    "island_registry_sync_interval",
    "matching_enabled",
    "offer_subscription_enabled",
    "offer_subscription_reconnect_delay_seconds",
    "offer_sync_enabled",
    "offer_sync_interval_seconds",
    "offer_sync_max_bandwidth_kbps",
    "subscription_max_reconnect_attempts",
]

LIVE_FIELDS = [
    "blockchain_rpc_url",
    "default_chain_id",
    "http_timeout",
    "offer_staleness_threshold_seconds",
    "offer_cache_ttl_seconds",
    "offer_event_stale_guard_enabled",
    "offer_per_chain_staleness",
    "offer_subscription_debounce_ms",
    "offer_subscription_fallback_to_polling",
    "offer_subscription_heartbeat_seconds",
    "subscription_silent_threshold_multiplier",
    "subscription_reconnect_interval_seconds",
    "gossip_backend",
    "gossip_broadcast_url",
    "lease_tracker_redis_url",
    "offer_search_index_enabled",
    "offer_search_index_backend",
    "offer_search_index_url",
    "offer_search_index_max_entries",
    "rate_limit_requests",
    "rate_limit_window_seconds",
]


def _settings_fields() -> set[str]:
    text = CONFIG.read_text()
    return set(re.findall(r"^    (\w+):\s", text, re.M))


def test_dead_fields_removed_from_settings() -> None:
    fields = _settings_fields()
    for name in DEAD_FIELDS:
        assert name not in fields, f"{name} still a Settings field"


def test_live_fields_kept() -> None:
    fields = _settings_fields()
    for name in LIVE_FIELDS:
        assert name in fields, f"{name} wrongly removed"


def test_dead_fields_have_no_readers() -> None:
    """Decisive: no src/ or tests/ file reads the deleted knobs."""
    app = REPO / "apps" / "trading"
    for name in DEAD_FIELDS:
        for p in list((app / "src").rglob("*.py")) + list((app / "tests").rglob("*.py")):
            text = p.read_text()
            assert not re.search(rf"settings\.{name}\b|getattr\(settings, [\"']{name}[\"']", text), (
                f"{p.relative_to(REPO)} still reads settings.{name}"
            )


def test_sync_island_registry_removed() -> None:
    svc = SRC / "services" / "chain_discovery.py"
    assert "def sync_island_registry" not in svc.read_text()
    # per-chain health + registry CRUD stay
    text = svc.read_text()
    for kept in ("register_chain", "list_chains", "get_chain", "get_chain_health"):
        assert f"def {kept}" in text


def test_bridge_client_wrapper_removed() -> None:
    assert not (SRC / "clients" / "bridge.py").exists()
    for p in (REPO / "apps" / "trading").rglob("*.py"):
        assert "trading_service.clients.bridge" not in p.read_text(), p


def test_bind_still_pinned_by_env_not_config() -> None:
    """main.py must keep reading TRADING_BIND_HOST/PORT directly."""
    main = (SRC / "main.py").read_text()
    assert 'os.getenv("TRADING_BIND_HOST"' in main
    assert 'os.getenv("TRADING_BIND_PORT"' in main
