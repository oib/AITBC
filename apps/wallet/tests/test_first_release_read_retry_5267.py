"""#5267 AUDIT-WALLET-ONE-FAILED-READ-PARKS-WITHDRAWAL-1 pins.

One failed read parked rows machine-terminal over nothing:

1. the withdraw lane's first-release restore gate swallowed a failed burn
   block read, scanned with no horizon (since_ts=0), degenerated to cap_hit
   at the scan limit, and parked a brand-new withdrawal needs_review_release
   — plus a CRITICAL alert — over a single dropped read. The sell lane never
   had the flaw: its lock-read failure raises into ReserveUnknownError, the
   transient shape the drains retry honestly. The withdraw lane now mirrors
   it exactly: exception / not-found / unreadable timestamp all raise —
   nothing is paid until the horizon is known, and the row releases by
   itself on the next pass.

2. the refund-time ETH payment scan gates (exchange + sell lanes) parked an
   already approved refund needs_review_sweep when the scan couldn't be
   reached once — the operator had to act a second time although nothing
   was wrong with the row. Scan failure is now not-yet: nothing signs until
   the scan succeeds (the protection is identical), the row keeps its
   retriable status, and the refund completes by itself when reads recover.
   Scan VERDICTS — match / cap_hit, the structural uncertainty the
   operator's attestation covers — still park exactly as before.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

WTX = "0x" + "aa" * 32
RECIPIENT = "0x" + "cc" * 20

# ---------------------------------------------------------------------------
# withdraw lane: _first_release_restore_gate
# ---------------------------------------------------------------------------


def _withdraw_harness(monkeypatch, *, burn_block, scan_verdict="clean", scan_raises=None):
    """Script the gate's five seams: ledger row, burn block read, exclusion
    set, ETH head, and the scan primitive. Returns (scan_calls, park_writes)."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import sell_escrow_settlement

    monkeypatch.setattr(gate, "get_withdrawal_by_ait_tx_hash", lambda h: {"ait_block_height": 500, "ait_tx_hash": WTX})
    monkeypatch.setattr(gate, "_first_release_exclusion_set", lambda h: set())
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "bb" * 20)

    if isinstance(burn_block, BaseException):

        async def _read_fail(height):
            raise burn_block

        monkeypatch.setattr(sell_escrow_settlement, "_fetch_block_by_height", _read_fail)
    else:

        async def _read_ok(height):
            return burn_block

        monkeypatch.setattr(sell_escrow_settlement, "_fetch_block_by_height", _read_ok)

    async def _rpc(method, params):
        return hex(20_000)

    monkeypatch.setattr(wdm, "_eth_rpc", _rpc)

    scan_calls: list[dict] = []

    async def _scan(rpc, **kwargs):
        scan_calls.append(kwargs)
        if scan_raises is not None:
            raise scan_raises
        return {"verdict": scan_verdict, "detail": "scripted", "tx_hash": None}

    monkeypatch.setattr(gate, "scan_first_release_evidence", _scan)

    park_writes: list[dict] = []

    async def _park(tx, status, **kwargs):
        park_writes.append({"status": status, **kwargs})
        return True

    monkeypatch.setattr(wdm, "_update_status_with_retry", _park)
    return scan_calls, park_writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("node unreachable"),
        RuntimeError("HTTP 500"),
        None,  # block not found — the read returns nothing
    ],
    ids=["connection-error", "http-500", "block-not-found"],
)
async def test_failed_burn_read_is_transient_never_a_park(monkeypatch, failure):
    """DEFECT p1-p3 — the audit's three failure shapes verbatim: one failed
    read of the withdrawal's block is the transient retry shape
    (ReserveUnknownError — what the drains retry), the scan never runs
    without the horizon, and the row is never parked. Pre-fix the read was
    swallowed, the scan ran deep, cap_hit parked the row."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge.bridge_float_reserve import ReserveUnknownError

    scan_calls, park_writes = _withdraw_harness(monkeypatch, burn_block=failure, scan_verdict="cap_hit")

    with pytest.raises(ReserveUnknownError):
        await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))

    assert scan_calls == [], "the scan must never run without the burn-time horizon"
    assert park_writes == [], f"a transient read failure must never park: {park_writes}"


@pytest.mark.asyncio
async def test_unreadable_timestamp_is_transient_too(monkeypatch):
    """DEFECT-adjacent p4 — a block that exists but carries no readable
    timestamp is the same unknown-horizon shape: retried, never parked."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge.bridge_float_reserve import ReserveUnknownError

    scan_calls, park_writes = _withdraw_harness(monkeypatch, burn_block={"timestamp": None})

    with pytest.raises(ReserveUnknownError):
        await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert scan_calls == []
    assert park_writes == []


@pytest.mark.asyncio
async def test_one_failed_read_followed_by_a_good_one(monkeypatch):
    """DEFECT p5 — the audit's done-when verbatim: one failed read followed
    by a good one. The first pass raises the transient shape with nothing
    scanned and nothing parked; the second pass reads the burn, scans with
    the correct horizon, and passes clean — the row releases without any
    operator action."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import sell_escrow_settlement
    from wallet_app.bridge.bridge_float_reserve import ReserveUnknownError

    scan_calls, park_writes = _withdraw_harness(monkeypatch, burn_block=ConnectionError("down"))

    with pytest.raises(ReserveUnknownError):
        await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert scan_calls == [] and park_writes == []

    async def _read_ok(height):
        return {"timestamp": "2026-12-01T10:00:00+00:00"}

    monkeypatch.setattr(sell_escrow_settlement, "_fetch_block_by_height", _read_ok)

    # the second pass returns silently — the gate is open
    await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert len(scan_calls) == 1, "the scan runs exactly once, with the horizon known"
    # the horizon derives from the burn time minus the clock-skew margin
    assert scan_calls[0]["since_ts"] > 0
    assert park_writes == []


@pytest.mark.asyncio
async def test_working_read_clean_scan_passes(monkeypatch):
    """CONTROL p6 — the audit's control row: the read works and the scan is
    clean — the gate passes silently, exactly as before."""
    from wallet_app.bridge import bridge_release_gate as gate

    scan_calls, park_writes = _withdraw_harness(
        monkeypatch, burn_block={"timestamp": "2026-12-01T10:00:00+00:00"}, scan_verdict="clean"
    )

    await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert len(scan_calls) == 1
    assert park_writes == []


@pytest.mark.asyncio
async def test_genuine_cap_hit_still_parks(monkeypatch):
    """CONTROL p7 — done-when 2: a row that really is too old to check is
    still parked. The burn read works, the scan runs over real history and
    comes back cap_hit — the machine-terminal hold is the correct outcome."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    scan_calls, park_writes = _withdraw_harness(
        monkeypatch, burn_block={"timestamp": "2020-01-01T00:00:00+00:00"}, scan_verdict="cap_hit"
    )

    with pytest.raises(ReserveHeldError):
        await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert len(park_writes) == 1
    assert park_writes[0]["status"] == "needs_review_release"


@pytest.mark.asyncio
async def test_match_verdict_still_parks(monkeypatch):
    """CONTROL p8 — the protection itself is untouched: a scan match (the
    payment may already exist on chain) parks exactly as before."""
    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge.bridge_release_gate import ReserveHeldError

    scan_calls, park_writes = _withdraw_harness(
        monkeypatch, burn_block={"timestamp": "2026-12-01T10:00:00+00:00"}, scan_verdict="match"
    )

    with pytest.raises(ReserveHeldError):
        await gate._first_release_restore_gate(WTX, RECIPIENT, Decimal("0.01"))
    assert len(park_writes) == 1
    assert park_writes[0]["status"] == "needs_review_release"


# ---------------------------------------------------------------------------
# exchange lane: _refund_eth_payment_scan_gate
# ---------------------------------------------------------------------------


def _exchange_row() -> dict:
    return {
        "id": "ex1",
        "kind": "trade",
        "status": "refund_pending",
        "seller_eth_address": RECIPIENT,
        "eth_amount": "0.01",
        "created_at": "2026-12-01T10:00:00+00:00",
    }


def _exchange_harness(monkeypatch, *, scan_result, clearance="approved"):
    from wallet_app.bridge import exchange_settlement_driver as drv

    async def _clearance(cfg, row):
        return clearance

    monkeypatch.setattr(drv, "_evaluate_operator_clearance", _clearance)

    async def _scan(rpc, **kwargs):
        return scan_result

    monkeypatch.setattr(drv, "try_refund_payment_scan", _scan)
    monkeypatch.setattr(drv, "_first_release_exclusion_set", lambda h: set())

    hold_writes: list[dict] = []

    async def _mirror(cfg, row, status, **kwargs):
        hold_writes.append({"status": status, **kwargs})
        return True

    monkeypatch.setattr(drv, "_set_status_and_mirror", _mirror)
    return hold_writes


@pytest.mark.asyncio
async def test_exchange_scan_outage_is_retried_never_parked(monkeypatch):
    """DEFECT p9 — the approved refund the audit names: the scan can't be
    reached once, the gate blocks this pass (True — nothing signed) but the
    row is NOT parked. Pre-fix the row went needs_review_sweep
    machine-terminal and the operator had to act a second time."""
    from wallet_app.bridge import exchange_settlement_driver as drv

    hold_writes = _exchange_harness(monkeypatch, scan_result=(None, "rpc unreachable"))

    blocked = await drv._refund_eth_payment_scan_gate(SimpleNamespace(), _exchange_row(), "refund_pending")

    assert blocked is True, "nothing may be signed while the scan has not succeeded"
    assert hold_writes == [], f"a transient scan failure must never park: {hold_writes}"


@pytest.mark.asyncio
async def test_exchange_scan_outage_then_recovery_completes(monkeypatch):
    """DEFECT p10 — the full two-turn shape: outage parks nothing, and when
    reads recover the scan succeeds clean and the gate opens — the refund
    completes by itself, no second operator action."""
    from wallet_app.bridge import exchange_settlement_driver as drv

    state = {"scan": (None, "rpc unreachable")}

    async def _scan(rpc, **kwargs):
        return state["scan"]

    monkeypatch.setattr(drv, "try_refund_payment_scan", _scan)
    monkeypatch.setattr(drv, "_first_release_exclusion_set", lambda h: set())

    async def _clearance(cfg, row):
        return "approved"

    monkeypatch.setattr(drv, "_evaluate_operator_clearance", _clearance)

    hold_writes: list[dict] = []

    async def _mirror(cfg, row, status, **kwargs):
        hold_writes.append({"status": status, **kwargs})
        return True

    monkeypatch.setattr(drv, "_set_status_and_mirror", _mirror)

    row = _exchange_row()
    blocked = await drv._refund_eth_payment_scan_gate(SimpleNamespace(), row, "refund_pending")
    assert blocked is True and hold_writes == []

    state["scan"] = ({"verdict": "clean"}, None)
    blocked = await drv._refund_eth_payment_scan_gate(SimpleNamespace(), row, "refund_pending")
    assert blocked is False, "a clean scan after recovery must open the gate"
    assert hold_writes == []


@pytest.mark.asyncio
async def test_exchange_match_verdict_still_parks(monkeypatch):
    """CONTROL p11 — scan VERDICTS still park: a match is the structural
    evidence shape the operator's reconciliation owns."""
    from wallet_app.bridge import exchange_settlement_driver as drv

    hold_writes = _exchange_harness(
        monkeypatch,
        scan_result=({"verdict": "match", "tx_hash": "0x" + "ee" * 32, "detail": "sealed"}, None),
        clearance="none",
    )

    blocked = await drv._refund_eth_payment_scan_gate(SimpleNamespace(), _exchange_row(), "refund_pending")
    assert blocked is True
    assert len(hold_writes) == 1
    assert hold_writes[0]["status"] == "needs_review_sweep"


# ---------------------------------------------------------------------------
# sell lane: _refund_eth_payment_gate
# ---------------------------------------------------------------------------


def _sell_row() -> dict:
    return {
        "ait_tx_hash": WTX,
        "status": "locked",
        "shop_eth_address": RECIPIENT,
        "eth_amount": "0.01",
        "created_at": "2026-12-01T10:00:00+00:00",
    }


def _sell_harness(monkeypatch, *, scan_result, clearance="approved"):
    from wallet_app.bridge import sell_escrow_settlement as ses

    async def _clearance(row, cfg):
        return clearance

    monkeypatch.setattr(ses, "_evaluate_operator_clearance", _clearance)

    async def _scan(rpc, **kwargs):
        return scan_result

    monkeypatch.setattr(ses, "try_refund_payment_scan", _scan)
    monkeypatch.setattr(ses, "_first_release_exclusion_set", lambda h: set())

    park_writes: list[dict] = []

    def _status_write(tx, status, **kwargs):
        park_writes.append({"status": status, **kwargs})
        return True

    monkeypatch.setattr(ses, "update_sell_lock_status", _status_write)
    monkeypatch.setattr(ses.wdm, "_is_valid_eth_address", lambda a: True)
    return park_writes


@pytest.mark.asyncio
async def test_sell_scan_outage_is_retried_never_parked(monkeypatch):
    """DEFECT p12 — the sell lane's same rule: one unreachable scan blocks
    the pass (False — nothing signed) but never parks the row. Pre-fix the
    row went needs_review_sweep over a single RPC outage."""
    from wallet_app.bridge import sell_escrow_settlement as ses

    park_writes = _sell_harness(monkeypatch, scan_result=(None, "rpc unreachable"))

    proceed = await ses._refund_eth_payment_gate(_sell_row(), None)

    assert proceed is False, "nothing may be signed while the scan has not succeeded"
    assert park_writes == [], f"a transient scan failure must never park: {park_writes}"


@pytest.mark.asyncio
async def test_sell_scan_outage_then_recovery_completes(monkeypatch):
    """DEFECT p13 — sell two-turn: outage, then recovery — the gate opens
    on the clean scan and the approved refund completes by itself."""
    from wallet_app.bridge import sell_escrow_settlement as ses

    state = {"scan": (None, "rpc unreachable")}

    async def _scan(rpc, **kwargs):
        return state["scan"]

    monkeypatch.setattr(ses, "try_refund_payment_scan", _scan)
    monkeypatch.setattr(ses, "_first_release_exclusion_set", lambda h: set())

    async def _clearance(row, cfg):
        return "approved"

    monkeypatch.setattr(ses, "_evaluate_operator_clearance", _clearance)

    park_writes: list[dict] = []

    def _status_write(tx, status, **kwargs):
        park_writes.append({"status": status, **kwargs})
        return True

    monkeypatch.setattr(ses, "update_sell_lock_status", _status_write)
    monkeypatch.setattr(ses.wdm, "_is_valid_eth_address", lambda a: True)

    row = _sell_row()
    proceed = await ses._refund_eth_payment_gate(row, None)
    assert proceed is False and park_writes == []

    state["scan"] = ({"verdict": "clean"}, None)
    proceed = await ses._refund_eth_payment_gate(row, None)
    assert proceed is True, "a clean scan after recovery must open the gate"
    assert park_writes == []


@pytest.mark.asyncio
async def test_sell_match_verdict_still_parks(monkeypatch):
    """CONTROL p14 — sell-side scan verdicts still park exactly as before."""
    from wallet_app.bridge import sell_escrow_settlement as ses

    park_writes = _sell_harness(
        monkeypatch,
        scan_result=({"verdict": "match", "tx_hash": "0x" + "ee" * 32, "detail": "sealed"}, None),
        clearance="none",
    )

    proceed = await ses._refund_eth_payment_gate(_sell_row(), None)
    assert proceed is False
    assert len(park_writes) == 1
    assert park_writes[0]["status"] == "needs_review_sweep"
