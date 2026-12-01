"""#3707: ``journalctl --grep`` exits 1 when nothing matches — that is an
empty result, not a 503. Real journalctl failures must still 503.
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import routers.journal as journal_mod
from main import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_recent_cache():
    journal_mod._recent_cache.clear()
    yield
    journal_mod._recent_cache.clear()


def _completed(returncode: int, stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


_PRIO_RECORD = '{"_SYSTEMD_UNIT":"aitbc-x.service","PRIORITY":"3","MESSAGE":"boom"}\n'


def _fake_run(*, prio_rc: int = 0, prio_stdout: str = "", grep_rc: int = 1, grep_stdout: str = ""):
    def fake(cmd, **_kw):
        if "-g" in cmd:
            return _completed(grep_rc, grep_stdout)
        return _completed(prio_rc, prio_stdout)

    return fake


def test_quiet_unit_grep_no_match_is_200_empty(client, monkeypatch):
    """The reported bug: a quiet unit made /api/journal/recent answer 503."""
    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run())
    monkeypatch.setattr(journal_mod, "_journald_reachable", lambda: True)
    resp = client.get("/api/journal/recent")
    assert resp.status_code == 200
    assert resp.json()["entries"] == []


def test_grep_no_match_keeps_priority_pass_entries(client, monkeypatch):
    """grep pass empty while the -p pass still returns systemd records."""
    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run(prio_stdout=_PRIO_RECORD))
    monkeypatch.setattr(journal_mod, "_journald_reachable", lambda: True)
    resp = client.get("/api/journal/recent")
    assert resp.status_code == 200
    assert [e["unit"] for e in resp.json()["entries"]] == ["aitbc-x.service"]


def test_grep_real_failure_still_503(client, monkeypatch):
    """Only exit 1 + empty stdout is 'no match'; other codes stay 503."""
    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run(grep_rc=2))
    resp = client.get("/api/journal/recent")
    assert resp.status_code == 503


def test_priority_pass_failure_still_503(client, monkeypatch):
    """The -p pass has no grep semantics — any non-zero exit is an outage."""
    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run(prio_rc=1))
    resp = client.get("/api/journal/recent")
    assert resp.status_code == 503


def test_grep_exit1_with_output_still_503(client, monkeypatch):
    """exit 1 carrying stdout is anomalous — treat as failure, not empty."""
    monkeypatch.setattr(journal_mod.subprocess, "run", _fake_run(grep_rc=1, grep_stdout=_PRIO_RECORD))
    resp = client.get("/api/journal/recent")
    assert resp.status_code == 503
