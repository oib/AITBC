"""#3321 pins — bridge polling toggle misreports.

Covers: strict boolean parse on POST /polling ("false" string used to
enable), auto_poll reported from actual task state, toggle persisted to
bridge_monitor_state, disabled loop sleeping POLL_INTERVAL without log
spam, and BRIDGE_POLL_INTERVAL<=0 rejected.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


@pytest.fixture
def bm_env(tmp_path, monkeypatch):
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_monitor as bm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()
    for name, value in {
        "_bridge_polling_enabled": True,
        "_polling_pref_loaded": False,
        "_bridge_monitor_task": None,
        "_bridge_monitor_thread": None,
        "_db_initialized": False,
    }.items():
        monkeypatch.setattr(bm, name, value)
    return bm, bridge_db


# --- strict boolean parse on POST /polling ---------------------------------


def test_polling_route_string_false_disables(bm_env):
    from wallet_app.bridge import bridge_routes as br

    out = br.set_bridge_polling({"enabled": "false"}, None)
    assert out["message"].endswith("disabled")


def test_polling_route_string_true_enables(bm_env):
    from wallet_app.bridge import bridge_routes as br

    out = br.set_bridge_polling({"enabled": "true"}, None)
    assert out["message"].endswith("enabled")


def test_polling_route_real_booleans(bm_env):
    from wallet_app.bridge import bridge_routes as br

    assert br.set_bridge_polling({"enabled": False}, None)["message"].endswith("disabled")
    assert br.set_bridge_polling({"enabled": True}, None)["message"].endswith("enabled")


def test_polling_route_rejects_junk(bm_env):
    from wallet_app.bridge import bridge_routes as br

    for bad in ("maybe", 1, 0, None, ["false"]):
        with pytest.raises(HTTPException) as ei:
            br.set_bridge_polling({"enabled": bad}, None)
        assert ei.value.status_code == 422


# --- auto_poll reports actual task state -----------------------------------


def test_auto_poll_false_without_watcher(bm_env):
    bm, _ = bm_env
    assert bm.bridge_auto_poll_active() is False


def test_auto_poll_true_only_with_live_task(bm_env):
    bm, _ = bm_env
    bm._bridge_monitor_task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    assert bm.bridge_auto_poll_active() is True
    bm._bridge_monitor_task = SimpleNamespace(done=lambda: True)  # type: ignore[assignment]
    assert bm.bridge_auto_poll_active() is False


def test_auto_poll_thread_alive_counts(bm_env):
    bm, _ = bm_env
    bm._bridge_monitor_thread = SimpleNamespace(is_alive=lambda: True)  # type: ignore[assignment]
    assert bm.bridge_auto_poll_active() is True


def test_auto_poll_toggle_off_is_false_even_with_task(bm_env):
    bm, _ = bm_env
    bm._bridge_polling_enabled = False
    bm._bridge_monitor_task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    assert bm.bridge_auto_poll_active() is False


# --- toggle persistence ------------------------------------------------------


def test_toggle_persists_and_restores(bm_env):
    bm, bridge_db = bm_env

    bm.set_bridge_polling_enabled(False)
    assert bridge_db.get_monitor_state(bm._POLLING_STATE_KEY) == "false"

    # simulate restart: fresh in-memory state, pref not yet loaded
    bm._bridge_polling_enabled = True
    bm._polling_pref_loaded = False
    bm._load_polling_pref()
    assert bm.is_bridge_polling_enabled() is False

    bm.set_bridge_polling_enabled(True)
    assert bridge_db.get_monitor_state(bm._POLLING_STATE_KEY) == "true"


def test_set_toggle_survives_missing_ledger(bm_env, monkeypatch):
    bm, _ = bm_env

    def _boom():
        raise OSError("ledger unavailable")

    monkeypatch.setattr(bm, "init_db", _boom)
    monkeypatch.setattr(bm, "_db_initialized", False)
    # in-memory toggle still applies when the persist write fails
    assert bm.set_bridge_polling_enabled(False) is False
    assert bm.is_bridge_polling_enabled() is False


# --- disabled loop: quiet sleep ----------------------------------------------


@pytest.mark.asyncio
async def test_disabled_loop_sleeps_interval_without_log_spam(bm_env, monkeypatch, caplog):
    bm, _ = bm_env
    monkeypatch.setattr(bm, "BRIDGE_ENABLED", True)
    monkeypatch.setattr(bm, "DEPOSIT_MONITOR_ENABLED", True)
    monkeypatch.setattr(bm, "ETH_WALLET_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setattr(bm, "POLL_INTERVAL", 1)
    bm._bridge_polling_enabled = False

    polls = 0

    async def fake_poll():
        nonlocal polls
        polls += 1
        return {"skipped": True, "recorded": 0}

    monkeypatch.setattr(bm, "poll_once", fake_poll)

    with caplog.at_level(logging.INFO):
        task = asyncio.ensure_future(bm.monitor_loop())
        await asyncio.sleep(0.4)
        disabled_logs = [r for r in caplog.records if "auto-poll disabled" in r.getMessage()]
        assert len(disabled_logs) == 1, f"expected one disabled log, got {len(disabled_logs)}"
        assert polls == 0

        # re-enable: the inner sleep notices within one interval and resumes
        bm._bridge_polling_enabled = True
        await asyncio.sleep(1.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert polls > 0
    assert any("re-enabled" in r.getMessage() for r in caplog.records)


# --- POLL_INTERVAL<=0 rejected -------------------------------------------------


def test_poll_interval_nonpositive_rejected(monkeypatch):
    from wallet_app.bridge import bridge_monitor as bm

    monkeypatch.setenv("BRIDGE_POLL_INTERVAL", "0")
    try:
        with pytest.raises(ValueError, match="BRIDGE_POLL_INTERVAL"):
            importlib.reload(bm)
    finally:
        monkeypatch.delenv("BRIDGE_POLL_INTERVAL", raising=False)
        importlib.reload(bm)
