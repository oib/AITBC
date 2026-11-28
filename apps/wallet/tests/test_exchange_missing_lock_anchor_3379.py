"""Pins for #3379 (AUDIT-WALLET-EXCHANGE-MISSING-LOCK-HASH-SKIPS-CHECKS-1).

A settlement row with no ``lock_tx_hash`` was treated as legacy and skipped
every canonical/seal-depth lock check on both the ETH release
(``_release_admission_gate``) and the escrow sweeps (``_escrow_sweep``) —
but new rows can also be born without it (sell order pruned or NULL
``backing_tx_hash`` at first sight).

Fix: ``_legacy_anchorless`` limits the pass to rows created before the
anchor column existed (#2888, 2026-11-24); anything newer without a hash
fails closed — needs_review on the release side, needs_review_sweep on
the sweep side (same park a reorged lock gets).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import wallet_app.bridge.exchange_settlement_driver as drv

NEW_ROW = {"id": "exs_new", "status": "locked", "lock_tx_hash": None, "created_at": "2026-11-28 10:00:00"}
LEGACY_ROW = {"id": "exs_old", "status": "locked", "lock_tx_hash": None, "created_at": "2026-11-01 10:00:00"}


# --- the legacy boundary -----------------------------------------------------


def test_legacy_anchorless_boundary():
    assert drv._legacy_anchorless(LEGACY_ROW) is True
    assert drv._legacy_anchorless(NEW_ROW) is False
    # Missing created_at fails closed — never assume legacy.
    assert drv._legacy_anchorless({"id": "x", "lock_tx_hash": None}) is False


def test_anchorless_requires_both_conditions():
    """_legacy_anchorless is only consulted when lock_tx_hash is absent;
    the helper itself answers the created_at question only."""
    assert drv._legacy_anchorless({"created_at": "2026-11-23 23:59:59"}) is True
    assert drv._legacy_anchorless({"created_at": "2026-11-25 00:00:00"}) is False


# --- release admission gate ---------------------------------------------------


@pytest.mark.asyncio
async def test_release_gate_parks_new_anchorless_row(monkeypatch):
    writes = []

    async def fake_update(row_id, status, **fields):
        writes.append((row_id, status, fields))
        return True

    monkeypatch.setattr(drv, "_update_with_retry", fake_update)
    admitted = await drv._release_admission_gate(None, dict(NEW_ROW))
    assert admitted is False, "anchor-less new row must not release ETH"
    assert len(writes) == 1
    row_id, status, fields = writes[0]
    assert row_id == "exs_new"
    assert status == "needs_review"
    assert "no lock_tx_hash anchor" in fields["error"]
    assert fields["expected_statuses"] == {"locked"}


@pytest.mark.asyncio
async def test_release_gate_legacy_row_still_passes(monkeypatch):
    async def fake_update(*a, **k):  # pragma: no cover - must not be called
        raise AssertionError("legacy row must not be written by the anchor check")

    monkeypatch.setattr(drv, "_update_with_retry", fake_update)
    assert await drv._release_admission_gate(None, dict(LEGACY_ROW)) is True


@pytest.mark.asyncio
async def test_release_gate_anchor_present_unchanged(monkeypatch):
    """A row WITH lock_tx_hash keeps the #2888 canonical recheck — the
    anchor-less branch must not interfere."""
    seen = {}

    async def fake_state(h):
        seen["hash"] = h
        return "sealed", {"block_height": 100}

    monkeypatch.setattr(drv, "_inbound_lock_state", fake_state)
    monkeypatch.setattr(drv.sellmon, "_chain_height", AsyncMock(return_value=200))
    row = {**NEW_ROW, "lock_tx_hash": "0x" + "cd" * 32}
    # cfg.seal_depth needed — pass a stub.
    cfg = type("C", (), {"seal_depth": 3})()
    assert await drv._release_admission_gate(cfg, row) is True
    assert seen["hash"] == "0x" + "cd" * 32


# --- escrow sweep side ---------------------------------------------------------


@pytest.mark.asyncio
async def test_escrow_sweep_parks_new_anchorless_row(monkeypatch):
    monkeypatch.setattr(drv, "_inflight_sweep", lambda *a, **k: False)
    mirror = AsyncMock(return_value=True)
    monkeypatch.setattr(drv, "_set_status_and_mirror", mirror)

    out = await drv._escrow_sweep(None, dict(NEW_ROW), "settling", "queued_fee_settle")
    assert out == "reorged", "anchor-less sweep must take the same park as a reorged lock"
    assert mirror.await_count == 1
    args, kwargs = mirror.await_args
    assert args[2] == "needs_review_sweep"
    assert "no lock_tx_hash anchor" in kwargs["error"]


@pytest.mark.asyncio
async def test_escrow_sweep_legacy_row_passes_anchor_check(monkeypatch):
    """Legacy anchor-less rows keep the pre-#3379 pass — prove it by
    reaching past the anchor branch into _expected_sweep."""
    monkeypatch.setattr(drv, "_inflight_sweep", lambda *a, **k: False)
    monkeypatch.setattr(drv, "_set_status_and_mirror", AsyncMock(return_value=True))

    def boom(cfg, row):  # pragma: no cover - sentinel
        raise RuntimeError("reached _expected_sweep — anchor check passed")

    monkeypatch.setattr(drv, "_expected_sweep", boom)
    with pytest.raises(RuntimeError, match="reached _expected_sweep"):
        await drv._escrow_sweep(None, dict(LEGACY_ROW), "settling", "queued_fee_settle")
