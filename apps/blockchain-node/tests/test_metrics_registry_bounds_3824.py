"""MEM-METRICS-DYNKEYS-1 (#3824): the legacy MetricsRegistry must be bounded.

The registry keys series by plain metric name and several call sites build
dynamic f-string names embedding suffixes (chain ids, proposer ids, reason
tokens). Every key is permanent, so any future user-controlled label is an
unbounded memory leak. These pins lock the bounding semantics:

- distinct keys per dict are capped (default 10000, far above the ~300
  static + bounded-dynamic series the tree actually uses);
- keys beyond the cap are dropped — never merged into another series, so
  no legitimate series is ever corrupted;
- the pre-seeded alert counters and every other early static key survive
  any amount of pathological dynamic-key flooding;
- drops are observable: a once-logged warning plus drop-count series in
  ``render_prometheus`` (emitted only when drops occurred, so the output
  for healthy registries is byte-identical to before).
"""

from __future__ import annotations

import logging

import pytest

from aitbc_chain.metrics import ALERT_PATH_COUNTERS, MetricsRegistry

# The alert-path counters metrics.py pre-seeds at import time (metrics.py
# bottom). They must never be dropped or merged. Sourced from the module
# constant so a newly pre-seeded counter is covered automatically.
ALERT_COUNTERS = ALERT_PATH_COUNTERS


def test_counter_key_growth_is_bounded() -> None:
    reg = MetricsRegistry(max_keys=64)
    for i in range(5000):
        reg.increment(f"mempool_tx_added_total_chain{i}")
    assert len(reg._counters) == 64
    # The first keys inserted retain their exact values — nothing merged.
    assert reg._counters["mempool_tx_added_total_chain0"] == 1.0


def test_gauge_and_summary_key_growth_is_bounded() -> None:
    reg = MetricsRegistry(max_keys=32)
    for i in range(1000):
        reg.set_gauge(f"mempool_size_chain{i}", float(i))
        reg.observe(f"observe_{i}", float(i))
    assert len(reg._gauges) == 32
    assert len(reg._summaries) == 32


def test_default_cap_is_generous() -> None:
    # The tree carries ~257 static literal names + 25 bounded dynamic
    # families; the default cap must be far above that so no legitimate
    # series ever drops.
    reg = MetricsRegistry()
    assert reg.max_keys >= 10000


def test_default_cap_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AITBC_METRICS_REGISTRY_MAX_KEYS", "128")
    reg = MetricsRegistry()
    assert reg.max_keys == 128
    for i in range(200):
        reg.increment(f"k{i}")
    assert len(reg._counters) == 128


def test_existing_keys_still_update_when_full() -> None:
    reg = MetricsRegistry(max_keys=4)
    for name in ("a", "b", "c", "d"):
        reg.increment(name)
    for i in range(100):
        reg.increment(f"extra_{i}")
    reg.increment("a", 5.0)
    reg.set_gauge("a", 7.0)  # gauge dict is separate, not full yet
    assert reg._counters["a"] == 6.0
    assert len(reg._counters) == 4


def test_alert_counters_survive_pathological_flooding() -> None:
    reg = MetricsRegistry()  # default cap
    for name in ALERT_COUNTERS:
        reg.increment(name, 0.0)
    # Flood with far more distinct dynamic keys than the default cap.
    for i in range(20000):
        reg.increment(f"poa_blocks_proposed_total_0xdeadbeef{i}")
    for name in ALERT_COUNTERS:
        assert name in reg._counters, f"alert counter {name} was dropped"
    rendered = reg.render_prometheus()
    for name in ALERT_COUNTERS:
        assert f"{name} 0.0" in rendered


def test_dropped_keys_are_never_merged_into_other_series() -> None:
    reg = MetricsRegistry(max_keys=2)
    reg.increment("real_metric_total", 3.0)
    reg.increment("other_metric_total", 1.0)
    for i in range(10):
        reg.increment(f"rogue_{i}", 100.0)
    # Neither existing series absorbed the dropped increments.
    assert reg._counters["real_metric_total"] == 3.0
    assert reg._counters["other_metric_total"] == 1.0
    assert len(reg._counters) == 2


def test_drops_are_observable_in_render() -> None:
    reg = MetricsRegistry(max_keys=2)
    reg.increment("a")
    reg.increment("b")
    for i in range(5):
        reg.increment(f"dropped_{i}")
    rendered = reg.render_prometheus()
    assert "metrics_registry_keys_dropped_total" in rendered


def test_no_drop_series_when_nothing_dropped() -> None:
    reg = MetricsRegistry(max_keys=16)
    reg.increment("a")
    rendered = reg.render_prometheus()
    assert "metrics_registry_keys_dropped_total" not in rendered


def test_render_format_unchanged_for_healthy_registry() -> None:
    reg = MetricsRegistry(max_keys=16)
    reg.increment("blocks_proposed_total", 2.0)
    reg.set_gauge("chain_head_height", 42.0)
    reg.observe("block_interval_seconds", 5.0)
    assert reg.render_prometheus() == (
        "# TYPE blocks_proposed_total counter\n"
        "blocks_proposed_total 2.0\n"
        "# TYPE chain_head_height gauge\n"
        "chain_head_height 42.0\n"
        "# TYPE block_interval_seconds summary\n"
        "block_interval_seconds_count 1.0\n"
        "block_interval_seconds_sum 5.0\n"
    )


def test_drop_warning_logged_once_per_kind(caplog: pytest.LogCaptureFixture) -> None:
    reg = MetricsRegistry(max_keys=1)
    reg.increment("kept")
    with caplog.at_level(logging.WARNING, logger="aitbc_chain.metrics"):
        for i in range(50):
            reg.increment(f"dropped_{i}")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "dropped" in r.getMessage().lower()]
    assert len(warnings) == 1
    assert "kept" not in warnings[0].getMessage()


def test_reset_clears_drop_state() -> None:
    reg = MetricsRegistry(max_keys=2)
    reg.increment("a")
    reg.increment("b")
    reg.increment("dropped")
    assert "metrics_registry_keys_dropped_total" in reg.render_prometheus()
    reg.reset()
    assert "metrics_registry_keys_dropped_total" not in reg.render_prometheus()
    # After reset the full key space is available again.
    reg.increment("dropped")
    assert reg._counters["dropped"] == 1.0


def test_refunded_source_row_counter_preseeded() -> None:
    """#4474: BridgeFinalizerRefundedSourceRow reads this counter — it must
    be in the pre-seed list or the first refunded source row is invisible
    to increase()[15m] (the dead-rule-check flagged it fleet-wide)."""
    assert "bridge_finalizer_refunded_source_row_total" in ALERT_PATH_COUNTERS


def test_persist_failed_counter_preseeded() -> None:
    """#4709: MempoolRequeuePersistFailed reads increase()[10m] on this
    counter — it must be in the pre-seed list or the first abort-requeue
    double-failure (a possible silent tx loss) can never fire the alert."""
    assert "mempool_requeue_persist_failed_total" in ALERT_PATH_COUNTERS


def test_preinitialise_renders_every_alert_series_at_zero() -> None:
    """#4803: every pre-seeded series must render at 0 — that is the whole
    point (absent-vs-zero must never be ambiguous for the dead-rule check
    and for increase()'s first-event baseline)."""
    from aitbc_chain.metrics import ALERT_PATH_GAUGES, preinitialise_alert_path_series

    reg = MetricsRegistry()
    preinitialise_alert_path_series(reg)
    prom = reg.render_prometheus()
    for name in ALERT_PATH_COUNTERS:
        assert f"# TYPE {name} counter" in prom
        assert f"{name} 0.0" in prom
    for name in ALERT_PATH_GAUGES:
        assert f"# TYPE {name} gauge" in prom
        assert f"{name} 0.0" in prom
