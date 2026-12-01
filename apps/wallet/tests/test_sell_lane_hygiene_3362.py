"""Pins for #3362 AUDIT-WALLET-SELL-LANE-DEAD-MISLEADING-CODE-1.

- POST /polling now pauses all three auto-poll lanes (deposit, sell,
  exchange) — the sell/exchange setters were dead code before.
- start_sell_monitoring no longer falls back to a thread: the shared
  AIT_ESCROW_SWEEP_LOCK is loop-bound, so a second loop would split its
  exclusion (same fix #3380 made on the exchange lane).
- insert_sell_lock uses a full uuid and distinguishes ait_tx_hash dedupe
  from an id-PK collision instead of letting INSERT OR IGNORE swallow it.
- The poll counts/logs only real inserts.
- The unreachable write-off note is gone (pre-release rows can never have
  a released ETH leg — the status gate refuses them first).
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

from wallet_app.bridge import bridge_routes, sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import init_db, insert_sell_lock

SHOP_AIT = "0x4444444444444444444444444444444444444444"


@pytest.fixture
def sell_db(tmp_path, monkeypatch):
    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(sellmon, "_db_initialized", False)
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield


def _lock(ait_tx_hash: str, **kw) -> str | None:
    return insert_sell_lock(
        ait_tx_hash=ait_tx_hash,
        shop_ait_address=SHOP_AIT,
        amount_ait=Decimal("10"),
        eth_amount=Decimal("0.001"),
        **kw,
    )


class TestPollingPauseWiring:
    def test_polling_route_flips_all_three_lanes(self, monkeypatch):
        calls = []
        import wallet_app.bridge.exchange_settlement_monitor as esm

        # set_bridge_polling_enabled is bound into bridge_routes at import
        # time — patch the route module's reference, not the source module.
        monkeypatch.setattr(bridge_routes, "set_bridge_polling_enabled", lambda e: calls.append(("deposit", e)))
        monkeypatch.setattr(sellmon, "set_sell_polling_enabled", lambda e: calls.append(("sell", e)))
        monkeypatch.setattr(esm, "set_exchange_polling_enabled", lambda e: calls.append(("exchange", e)))

        out = bridge_routes.set_bridge_polling({"enabled": False}, _admin=None)
        assert out["success"] is True
        assert calls == [("deposit", False), ("sell", False), ("exchange", False)]

    def test_sell_pause_flag_roundtrip_and_status_doc(self, sell_db, monkeypatch):
        # Disabled config keeps sell_status_document on its early-return
        # path — auto_poll is reported regardless of lane config.
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (False, "off"))
        try:
            sellmon.set_sell_polling_enabled(False)
            assert sellmon.is_sell_polling_enabled() is False
            assert sellmon.sell_status_document()["auto_poll"] is False
        finally:
            sellmon.set_sell_polling_enabled(True)
        assert sellmon.sell_status_document()["auto_poll"] is True


class TestNoThreadFallback:
    def test_no_loop_logs_error_returns_none(self, monkeypatch, caplog):
        """Outside a running loop the sell monitor must refuse loudly —
        a thread fallback would run sell_monitor_loop on a second loop
        sharing the loop-bound AIT_ESCROW_SWEEP_LOCK."""
        monkeypatch.setattr(sellmon, "sell_config_status", lambda: (True, ""))
        monkeypatch.setattr(sellmon, "_sell_config", lambda: None)
        monkeypatch.setattr(sellmon, "_validate_escrow_key", lambda cfg: None)
        with caplog.at_level(logging.ERROR, logger="wallet_app.bridge.sell_escrow_monitor"):
            assert sellmon.start_sell_monitoring() is None
        assert any("No running event loop" in r.getMessage() for r in caplog.records)


class TestLockInsertIntegrity:
    def test_full_uuid_lock_id(self, sell_db):
        lock_id = _lock("0x" + "d1" * 32)
        assert lock_id is not None
        assert lock_id.startswith("sell_")
        assert len(lock_id) == len("sell_") + 32  # full uuid hex, not 8

    def test_ait_tx_hash_dedupe_returns_none(self, sell_db):
        txh = "0x" + "d2" * 32
        assert _lock(txh) is not None
        assert _lock(txh) is None  # same ait_tx_hash — dedupe, not an error

    def test_id_collision_raises_not_silent(self, sell_db, monkeypatch):
        """A generated-id PK collision with a *different* ait_tx_hash must
        raise — INSERT OR IGNORE used to swallow it and lose the lock."""
        fixed = uuid.UUID(int=0xDEADBEEF)
        monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
        assert _lock("0x" + "d3" * 32) is not None
        with pytest.raises(RuntimeError, match="conflict"):
            _lock("0x" + "d4" * 32)
