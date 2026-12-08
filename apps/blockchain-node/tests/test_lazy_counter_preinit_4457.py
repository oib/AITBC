"""#4457 pins — labelled counter children must exist before their first event.

``prometheus_client`` only materialises a labelled child on first
``.labels()`` access, so a counter born at 1 on its first increment is
invisible to ``rate``/``increase`` — Prometheus cannot count a series'
first sample, and the fleet's five lazy-counter alerts (incl. critical
``ChainIsolationViolationDetected``) would stay silent on exactly the
first-event-per-label-set shape they exist to catch.

Fixes pinned here:

- ``messaging_metrics.preinitialise_messaging_read_series`` materialises
  every ``route`` child of the three read counters at import — the route
  set is fixed in code (``READ_ROUTES``), pinned equal to the
  ``@_observed("...")`` decorators in ``rpc/messaging.py``;
- ``metrics.preinitialise_broadcast_skip_series`` materialises the
  ``chain_id`` children for the configured chain set, called from the
  app lifespan;
- the open-label counters (chain isolation / cross-chain / bridge
  mismatch / chain-id validation) stay lazy by design — their alert
  rules carry series-birth clauses instead (ops side, aitbc-ops).
"""

from __future__ import annotations

import re
from pathlib import Path

from aitbc_chain import messaging_metrics
from aitbc_chain.metrics import poa_broadcast_skipped_total, preinitialise_broadcast_skip_series


def _sample_labels(counter) -> set[str]:
    """Label values present across a single-label counter's samples."""
    out: set[str] = set()
    for metric in counter.collect():
        for sample in metric.samples:
            if "route" in sample.labels:
                out.add(sample.labels["route"])
            if "chain_id" in sample.labels:
                out.add(sample.labels["chain_id"])
    return out


def test_read_routes_cover_every_observed_route() -> None:
    """READ_ROUTES must equal the @_observed decorator set in the router —
    a new route without a pre-initialised child reopens the first-event
    hole for that route."""
    router = Path(messaging_metrics.__file__).with_name("rpc") / "messaging.py"
    decorated = set(re.findall(r'@_observed\("([^"]+)"\)', router.read_text()))
    assert decorated == set(messaging_metrics.READ_ROUTES)


def test_messaging_read_counters_preinitialised_for_all_routes() -> None:
    for counter in (
        messaging_metrics.reads_total,
        messaging_metrics.read_errors_total,
        messaging_metrics.read_client_errors_total,
    ):
        assert _sample_labels(counter) == set(messaging_metrics.READ_ROUTES)


def test_broadcast_skip_series_preinitialised_per_known_chain(monkeypatch) -> None:
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "supported_chains", "chain-x,chain-y")
    monkeypatch.setattr(settings, "bridge_supported_chains", "chain-z")
    monkeypatch.setattr(settings, "chain_id", "chain-x")

    preinitialise_broadcast_skip_series()

    labels = _sample_labels(poa_broadcast_skipped_total)
    assert {"chain-x", "chain-y", "chain-z"} <= labels


def test_lifespan_init_runs_without_error() -> None:
    """The startup hook must be safe to call (best-effort, non-fatal)."""
    from aitbc_chain import app as app_module

    app_module._init_lazy_counter_series()


def test_daemon_start_invokes_broadcast_skip_preinit() -> None:
    """#4457 respin: ``poa_broadcast_skipped_total`` is incremented ONLY in
    the node daemon (``consensus/poa_ops.py``) and exported on :9009 — the
    rpc app's lifespan call materialises children on :8202 where nothing
    ever increments them. ``BlockchainNode.start`` must invoke the daemon
    preinit or the first skip per chain stays invisible to increase[5m]."""
    import inspect

    from aitbc_chain.main import BlockchainNode

    assert "_preinitialise_daemon_metric_series" in inspect.getsource(BlockchainNode.start)


def test_daemon_preinit_materialises_broadcast_skip_children(monkeypatch) -> None:
    """The daemon hook itself materialises the configured chain_id children
    at 0 — same contract as the lifespan call, different process."""
    from aitbc_chain import main as main_mod
    from aitbc_chain.config import settings

    monkeypatch.setattr(settings, "supported_chains", "chain-daemon-x")
    monkeypatch.setattr(settings, "bridge_supported_chains", "")
    monkeypatch.setattr(settings, "chain_id", "chain-daemon-x")

    main_mod._preinitialise_daemon_metric_series()

    assert "chain-daemon-x" in _sample_labels(poa_broadcast_skipped_total)
