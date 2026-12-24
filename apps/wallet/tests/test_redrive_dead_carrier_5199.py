"""#5199 AUDIT-WALLET-REDRIVE-DEAD-CARRIER-1 — a reference-carrying transfer
that can never seal must not block the sweep forever.

The auditor verbatim: an exchange refund whose old transfer is dead can no
longer be restarted — redrive answers 'safe to sign fresh' with exit 0, but
every poll then defers forever because the scan treats the REJECTED (or
failed-never-sealed) carrier as inconclusive. "The row does not show why,
only the log does." Wanted:

- a transfer that can never seal (refused, nonce used up) does not block;
  a refused one whose nonce is still free can still seal and MUST keep
  blocking;
- if redrive says it is safe the next poll acts on it; otherwise the row
  shows the reason.

Read-not-tested siblings (auditor): the sell-lane reference scan and the
withdraw-refund scan share the shape — scan-level pins cover both.

Lane harness: the exchange settlement monitor environment, driving the real
refund sweep through _process_settlement exactly as the post-redrive poll
does — the row sits at refund_pending with the intent cleared (the redrive
write), the carrier sits in the scan window.
"""

from __future__ import annotations

import pytest

from test_exchange_settlement_monitor import _cfg, _trade_row
from test_restore_first_release_exchange_5092 import exchange_env as _exchange_env_imported
from wallet_app.bridge import exchange_settlement_monitor as esm
from wallet_app.bridge.bridge_db import get_exchange_settlement

# rebind — pytest discovers fixtures by module-level name; importing under
# the plain name makes ruff read every test parameter as a redefinition
exchange_env = _exchange_env_imported

ESCROW_PLACEHOLDER = "filled-per-test"


def _carrier(env, row, *, nonce, status, block_height=None):
    """One reference-carrying escrow outflow as the node's table lists it —
    the exact-reference (exs_lock) shape, adoption-capable when sealed."""
    return {
        "tx_hash": "0x" + "cd" * 32,
        "sender": env["escrow"],
        "recipient": row.get("buyer_address"),
        "value": 10_000_000_000,
        "block_height": block_height,
        "status": status,
        "payload": {"exs_lock": row["lock_tx_hash"]},
        "nonce": nonce,
    }


async def _drive_refund_sweep(env, row):
    """One post-redrive poll of the refund lane exactly as the monitor runs
    it: the row at refund_pending, intent cleared — the pre-sweep shape the
    redrive write produces."""
    cfg = _cfg(env)
    await esm._process_settlement(cfg, row)


@pytest.mark.asyncio
async def test_p1_control_no_carrier_refund_signs(exchange_env):
    """Both-ways control: with no carrier in the window the refund sweep
    signs exactly once — the baseline every era shares."""
    row = _trade_row(status="refund_pending")
    await _drive_refund_sweep(exchange_env, row)
    assert len(exchange_env["ait_sends"]) == 1, f"a clean refund sweep must sign — sends {exchange_env['ait_sends']}"


@pytest.mark.asyncio
async def test_p2_rejected_carrier_nonce_consumed_does_not_block(exchange_env):
    """The auditor's defect verbatim: the old transfer is listed as
    'rejected' and its nonce slot is consumed — it can never seal, so it
    must not block. Redrive said safe; this poll must act."""
    row = _trade_row(status="refund_pending")
    exchange_env["transfers"].append(_carrier(exchange_env, row, nonce=3, status="rejected"))
    exchange_env["escrow_nonce"] = 4  # the slot is consumed — the carrier is dead
    await _drive_refund_sweep(exchange_env, row)
    assert len(exchange_env["ait_sends"]) == 1, (
        f"a dead rejected carrier still blocks the sweep — the auditor's exact defect: {len(exchange_env['ait_sends'])} sends"
    )


@pytest.mark.asyncio
async def test_p3_failed_unsealed_carrier_nonce_consumed_does_not_block(exchange_env):
    """The auditor's second matrix row: listed as 'failed' without a block
    height, nonce consumed — dead, must not block."""
    row = _trade_row(status="refund_pending")
    exchange_env["transfers"].append(_carrier(exchange_env, row, nonce=3, status="failed"))
    exchange_env["escrow_nonce"] = 4
    await _drive_refund_sweep(exchange_env, row)
    assert len(exchange_env["ait_sends"]) == 1, (
        f"a dead failed-never-sealed carrier must not block — {len(exchange_env['ait_sends'])} sends"
    )


@pytest.mark.asyncio
async def test_p4_rejected_carrier_nonce_free_still_blocks(exchange_env):
    """The auditor's caution verbatim: a refused transfer whose nonce is
    still free CAN still seal — it must keep blocking. Fail-closed is the
    whole point of the scan; the dead-carrier logic must never weaken it."""
    row = _trade_row(status="refund_pending")
    exchange_env["transfers"].append(_carrier(exchange_env, row, nonce=5, status="rejected"))
    exchange_env["escrow_nonce"] = 4  # nonce 5 is still free — the carrier may yet seal
    await _drive_refund_sweep(exchange_env, row)
    assert exchange_env["ait_sends"] == [], "signing over a live carrier — the double-payment the scan exists to prevent"


@pytest.mark.asyncio
async def test_p4b_deferred_row_shows_the_reason(exchange_env):
    """The auditor's second sentence: when the row cannot act it must show
    why — not just the log. A live-carrier deferral must be readable on
    the row itself."""
    row = _trade_row(status="refund_pending")
    exchange_env["transfers"].append(_carrier(exchange_env, row, nonce=5, status="rejected"))
    exchange_env["escrow_nonce"] = 4
    await _drive_refund_sweep(exchange_env, row)
    fresh = get_exchange_settlement("trade", 1)
    error = str(fresh.get("error") or "")
    assert "unsealed" in error or "inconclusive" in error or "outflow" in error, (
        f"the deferred row carries no reason — the auditor's 'the row does not show why': error={error!r}"
    )


@pytest.mark.asyncio
async def test_p5_carrier_without_nonce_still_blocks(exchange_env):
    """Fail-closed on the unprovable edge: a reference-carrier row that
    does not even carry a nonce can never be proven dead — it must keep
    blocking exactly as before."""
    row = _trade_row(status="refund_pending")
    carrier = _carrier(exchange_env, row, nonce=3, status="rejected")
    del carrier["nonce"]
    exchange_env["transfers"].append(carrier)
    exchange_env["escrow_nonce"] = 4
    await _drive_refund_sweep(exchange_env, row)
    assert exchange_env["ait_sends"] == [], "signed although the carrier's deadness is unprovable"


# ---------------------------------------------------------------------------
# Scan-level sibling pins — the sell-lane and withdraw-refund scans share
# the shape (the auditor's read-not-tested note).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p6_sell_scan_dead_carrier_is_not_inconclusive(exchange_env, monkeypatch):
    """Sell lane, scan level: _scan_outflow_by_ref must not raise
    inconclusive over a dead rejected carrier — and must still raise over
    a live one. Runs inside the exchange harness for its db/cursor state;
    the scan seams are re-scripted in-test."""
    from types import SimpleNamespace

    from wallet_app.bridge import sell_escrow_monitor as sellmon
    from wallet_app.bridge import sell_escrow_settlement as ses

    escrow = exchange_env["escrow"]

    _state = {"page": [], "nonce": 4}

    async def _transfers_page(address, *, limit, before_id=None):
        rows = [t for t in _state["page"] if before_id is None or t.get("transaction_id", 0) < before_id]
        return rows[:limit]

    async def _below(address, before_id):
        return []

    async def _acct(address):
        return _state["nonce"], 0

    monkeypatch.setattr(sellmon, "_fetch_transfers_page", _transfers_page)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _below)
    monkeypatch.setattr(sellmon, "_account_view", _acct)
    cfg = SimpleNamespace(escrow_address=escrow)

    carrier = {
        "tx_hash": "0xdead",
        "sender": escrow,
        "block_height": None,
        "status": "rejected",
        "payload": {"sell_ref": "sr1"},
        "nonce": 3,
        "transaction_id": 1,
    }
    _state["page"] = [carrier]
    # nonce 4 > carrier nonce 3 — dead: the scan must prove absence, not raise
    result = await ses._scan_outflow_by_ref(cfg, "sr1")
    assert result is None, f"a dead carrier is not evidence — scan returned {result}"

    # nonce still free — the carrier may seal: inconclusive must survive
    _state["nonce"] = 3
    with pytest.raises(RuntimeError, match="unsealed|inconclusive"):
        await ses._scan_outflow_by_ref(cfg, "sr1")


@pytest.mark.asyncio
async def test_p7_withdraw_refund_scan_dead_carrier_is_not_inconclusive(exchange_env, monkeypatch):
    """Withdraw-refund lane, scan level: _scan_sealed_refund must not raise
    over a dead rejected carrier, and must still raise over a live one."""
    from wallet_app.bridge import bridge_refund as br
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    sender = "0x" + "ef" * 20
    _state = {"rows": [], "nonce": 4}

    async def _scan_page(wdm_arg, sender_arg, before_id):
        return [t for t in _state["rows"] if before_id is None or t.get("transaction_id", 0) < before_id]

    async def _acct(address):
        return _state["nonce"], 0

    monkeypatch.setattr(br, "_refund_scan_page", _scan_page)
    monkeypatch.setattr(sellmon, "_account_view", _acct)

    carrier = {
        "tx_hash": "0xbeef",
        "sender": sender,
        "block_height": None,
        "status": "rejected",
        "payload": {"withdrawal": "0xw1"},
        "nonce": 3,
        "transaction_id": 1,
    }
    _state["rows"] = [carrier]
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", sender)
    result = await br._scan_sealed_refund(wdm, "0xw1")
    assert result is None, f"a dead carrier is not evidence — scan returned {result}"

    _state["nonce"] = 3
    with pytest.raises(RuntimeError):
        await br._scan_sealed_refund(wdm, "0xw1")
