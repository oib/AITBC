"""#5258 AUDIT-MON-CONSENSUS-LOAD-ALERT-NOT-LOADED-1 — the load-failure counter
must exist before any failure, or the alert pipeline can never be verified.

The alert ``ConsensusStateLoadFailed`` evaluates
``increase(consensus_state_load_failed_total[10m]) > 0``. The counter registry
is lazy — a counter is created on first increment — so before the first real
failure the series exists nowhere: not in the node's /metrics output, not in
the remote-write pipeline, not on hub. The alert would still fire correctly
when a failure finally happens, but "no failures" is indistinguishable from
"broken pipeline" — and the row's done-when (the metric arrives on hub from
all four validators) is unverifiable.

The repair uses the established alert-path machinery (#4468 era):
``ALERT_PATH_COUNTERS`` is zero-seeded into the process registry at module
import, so the series exists from process start on every node. The class is
well-trodden — ``mempool_requeue_persist_failed_total`` (#4659),
``bridge_finalizer_refunded_source_row_total`` (#4474) and others are in the
tuple for exactly this reason; the audit's metric simply was never added.
"""

from __future__ import annotations

import uuid

import aitbc_chain.metrics as metrics_mod
from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.metrics import ALERT_PATH_COUNTERS, MetricsRegistry, preinitialise_alert_path_series


def _chain() -> str:
    return f"eager5258-{uuid.uuid4().hex[:8]}"


def _make(chain_id: str) -> MultiValidatorPoA:
    from pathlib import Path

    from aitbc_chain.database import get_engine
    from aitbc_chain.metadata import chain_metadata

    Path(settings.get_db_path(chain_id)).parent.mkdir(parents=True, exist_ok=True)
    engine = get_engine(chain_id, create_ok=True)
    chain_metadata.create_all(engine)
    consensus = MultiValidatorPoA(chain_id, load_state=False)
    for i in range(4):
        addr = f"0x{i:040x}"
        consensus.add_validator(addr, 1000.0)
        consensus.validators[addr].role = ValidatorRole.PROPOSER
    return consensus


def test_p1_the_counter_is_alert_path_registered():
    """The membership pin: the counter rides the established zero-seed tuple.
    The ops-side coverage pin (#4468, test_alert_path_counter_coverage.py)
    requires every tuple member to be rule-covered — membership here is what
    makes the ops rule deployment a checked contract rather than a hope."""
    assert "consensus_state_load_failed_total" in ALERT_PATH_COUNTERS


def test_p2_preinitialise_materialises_the_zero_series():
    """The done-when enabler on a fresh registry: after preinitialise — the
    exact call module import performs on the process singleton — the series
    renders at zero, so hub can observe it arriving from every validator
    long before anything goes wrong."""
    reg = MetricsRegistry()
    assert "consensus_state_load_failed_total" not in reg.render_prometheus()
    preinitialise_alert_path_series(reg)
    assert "consensus_state_load_failed_total 0.0" in reg.render_prometheus()


def test_p3_failed_load_increments_off_the_seeded_zero(monkeypatch):
    """The end-to-end shape the alert evaluates: seeded zero plus one real
    failure reads exactly 1 — increase()[10m] fires. Driven through the real
    MultiValidatorPoA.load_state with the audit's broken-row shape (#5212
    harness), so no link of the emission path is reimplemented."""
    import aitbc_chain.database as database
    from sqlalchemy.exc import SQLAlchemyError

    class _Broken:
        def __enter__(self):
            raise SQLAlchemyError("disk I/O error")

        def __exit__(self, *_a):
            return False

    fresh = MetricsRegistry()
    preinitialise_alert_path_series(fresh)
    monkeypatch.setattr(metrics_mod, "metrics_registry", fresh)
    consensus = _make(_chain())
    monkeypatch.setattr(database, "session_scope", lambda *a, **k: _Broken())
    consensus.load_state()
    assert "consensus_state_load_failed_total 1.0" in fresh.render_prometheus()


def test_p4_clean_load_leaves_the_seeded_zero_untouched(monkeypatch):
    """The control: a healthy startup never disturbs the series — the zero
    stays exactly zero, so a quiet fleet reads quiet, not noise."""
    fresh = MetricsRegistry()
    preinitialise_alert_path_series(fresh)
    monkeypatch.setattr(metrics_mod, "metrics_registry", fresh)
    consensus = _make(_chain())
    consensus.load_state()
    assert "consensus_state_load_failed_total 0.0" in fresh.render_prometheus()
