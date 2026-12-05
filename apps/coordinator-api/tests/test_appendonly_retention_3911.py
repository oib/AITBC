"""#3911 pins — AppendOnlyRetentionSweeper bounds the append-only tables.

* Rows older than the per-table retention window are deleted in batches;
  younger rows and NULL-window rows (unexpired consent) survive.
* ``retention_days <= 0`` disables a table; unavailable models are skipped
  without stopping the sweep.
* ChainParameterHistory is deliberately absent from the spec list —
  consensus replay data is archived with the chain, not purged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Column, DateTime, Integer, String, create_engine
from sqlalchemy.orm import declarative_base
from sqlmodel import Session, select

from coordinator_api.core import appendonly_retention as ar

Base = declarative_base()


class _OldTable(Base):
    __tablename__ = "old_table"

    id = Column(Integer, primary_key=True)
    payload = Column(String)
    ts = Column(DateTime)


class _NullableTable(Base):
    __tablename__ = "nullable_table"

    id = Column(Integer, primary_key=True)
    payload = Column(String)
    expires_at = Column(DateTime, nullable=True)


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/retention.db")
    Base.metadata.create_all(eng)
    return eng


def _session_factory(engine):
    return lambda: Session(engine)


def _seed(engine):
    now = datetime.now(UTC).replace(tzinfo=None)
    with Session(engine) as s:
        s.add_all(
            [
                _OldTable(payload="old1", ts=now - timedelta(days=100)),
                _OldTable(payload="old2", ts=now - timedelta(days=50)),
                _OldTable(payload="new", ts=now - timedelta(days=1)),
                _NullableTable(payload="expired", expires_at=now - timedelta(days=400)),
                _NullableTable(payload="unexpired", expires_at=now + timedelta(days=30)),
                _NullableTable(payload="noexpiry", expires_at=None),
            ]
        )
        s.commit()


def _spec(key, model, attr, days, nonnull=False):
    return ar._TableSpec(key, "unused.module", "Unused", attr, days, require_timestamp_nonnull=nonnull)


def test_purge_table_deletes_only_past_retention(engine, monkeypatch):
    _seed(engine)
    monkeypatch.setattr(ar, "_TABLE_SPECS", ())
    sweeper = ar.AppendOnlyRetentionSweeper(batch_size=2, max_per_run=100, session_factory=_session_factory(engine))
    spec = _spec("OLD", _OldTable, "ts", 30)
    counts = sweeper._purge_table(spec, _OldTable, datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30))
    assert counts == {"deleted": 2, "failed": 0}
    with Session(engine) as s:
        remaining = {r.payload for r in s.execute(select(_OldTable)).scalars()}
    assert remaining == {"new"}


def test_nullable_window_requires_nonnull(engine):
    """ConsentRecord semantics: only rows whose expires_at passed the cutoff go."""
    _seed(engine)
    sweeper = ar.AppendOnlyRetentionSweeper(batch_size=10, max_per_run=100, session_factory=_session_factory(engine))
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=365)
    spec = _spec("CONSENT", _NullableTable, "expires_at", 365, nonnull=True)
    counts = sweeper._purge_table(spec, _NullableTable, cutoff)
    assert counts["deleted"] == 1
    with Session(engine) as s:
        remaining = {r.payload for r in s.execute(select(_NullableTable)).scalars()}
    assert remaining == {"unexpired", "noexpiry"}


def test_zero_retention_disables_table(engine, monkeypatch):
    _seed(engine)
    spec = _spec("OLD", _OldTable, "ts", 30)
    monkeypatch.setattr(ar, "_TABLE_SPECS", (spec,))
    monkeypatch.setenv("COORDINATOR_RETENTION_OLD_DAYS", "0")
    sweeper = ar.AppendOnlyRetentionSweeper(session_factory=_session_factory(engine))
    results = sweeper.run_once()
    assert results == {}
    with Session(engine) as s:
        assert len(s.execute(select(_OldTable)).scalars().all()) == 3


def test_run_once_skips_unavailable_models(monkeypatch):
    monkeypatch.setattr(ar, "_TABLE_SPECS", (_spec("GHOST", object, "ts", 30),))
    sweeper = ar.AppendOnlyRetentionSweeper(session_factory=lambda: None)
    results = sweeper.run_once()
    assert results["GHOST"]["failed"] == 1


def test_chain_parameter_history_not_in_specs():
    """Consensus replay data must never be purged by the API sweeper."""
    assert all("chain_parameter" not in s.module.lower() for s in ar._TABLE_SPECS)


def test_retention_defaults_are_a_per_table_decision():
    """#4211: live-path tables default OFF; only the HIPAA pair carries a
    window, with consent aligned to the PHI log's 6-year retention."""
    defaults = {spec.key: spec.default_retention_days for spec in ar._TABLE_SPECS}
    assert defaults["PHI_ACCESS_LOG"] == 2190
    assert defaults["CONSENT_RECORD"] == defaults["PHI_ACCESS_LOG"]
    live_path_off = {
        "PRICING_HISTORY",
        "PRICING_AUDIT_LOG",
        "REPUTATION_EVENTS",
        "REWARD_EVENTS",
        "MARKET_METRICS",
        "EDGE_GPU_METRICS",
        "AGENT_EXECUTIONS",
        "AGENT_STEP_EXECUTIONS",
        "JOB_RECEIPTS",
    }
    assert live_path_off <= set(defaults)
    assert all(defaults[key] == 0 for key in live_path_off)
