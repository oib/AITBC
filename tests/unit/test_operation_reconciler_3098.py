"""#3098: OperationReconciler clamps retention/interval to sane minimums —
RETENTION_SECONDS<=0 would purge every terminal idempotency row and
SWEEP_INTERVAL_SECONDS<=0 would busy-loop the sweeper."""

import logging

import pytest

from aitbc.operation_reconciler import (
    _MIN_RETENTION_SECONDS,
    _MIN_SWEEP_INTERVAL_SECONDS,
    OperationReconciler,
)


def _reconciler(**kw):
    return OperationReconciler(lambda: None, **kw)  # type: ignore[arg-type,return-value]


@pytest.mark.parametrize("bad", [0, -1, -3600])
def test_zero_negative_retention_clamped(monkeypatch, bad):
    monkeypatch.setenv("OPS_RETENTION_SECONDS", str(bad))
    monkeypatch.delenv("OPS_SWEEP_INTERVAL_SECONDS", raising=False)
    r = _reconciler()
    assert r.retention_seconds == _MIN_RETENTION_SECONDS


@pytest.mark.parametrize("bad", [0, -1])
def test_zero_negative_interval_clamped(monkeypatch, bad):
    monkeypatch.setenv("OPS_SWEEP_INTERVAL_SECONDS", str(bad))
    monkeypatch.delenv("OPS_RETENTION_SECONDS", raising=False)
    r = _reconciler()
    assert r.interval_seconds == _MIN_SWEEP_INTERVAL_SECONDS


def test_explicit_args_clamped_and_logged(monkeypatch, caplog):
    monkeypatch.delenv("OPS_SWEEP_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("OPS_RETENTION_SECONDS", raising=False)
    with caplog.at_level(logging.WARNING, logger="aitbc.operation_reconciler"):
        r = _reconciler(interval_seconds=0, retention_seconds=-5)
    assert r.interval_seconds == _MIN_SWEEP_INTERVAL_SECONDS
    assert r.retention_seconds == _MIN_RETENTION_SECONDS
    assert any("clamping" in rec.message for rec in caplog.records)


def test_sane_values_pass_through(monkeypatch):
    monkeypatch.setenv("OPS_SWEEP_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("OPS_RETENTION_SECONDS", "7200")
    r = _reconciler()
    assert r.interval_seconds == 30
    assert r.retention_seconds == 7200


def test_defaults_unchanged(monkeypatch):
    monkeypatch.delenv("OPS_SWEEP_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("OPS_RETENTION_SECONDS", raising=False)
    r = _reconciler()
    assert r.interval_seconds == 300
    assert r.retention_seconds == 7 * 86400
