"""#5243 AUDIT-WALLET-APPROVAL-SURVIVES-RESTORE-1 — an approval in a
restored backup must not switch the payment check off.

The defect: resume-release stores operator_cleared on the row, the scan
never runs again, and the approval rides every backup written after it.
A restore from a backup taken after the approval but before the payment
was recorded leaves the row approved+unpaid while the ETH is already
with the customer on chain — the release pays again, or the refund pays
on top. The audit direction: the scan runs anyway; only evidence the
operator could have looked at — sealed BEFORE the attestation — is
covered. Evidence sealed after the attestation is not.

Pins drive the scan gates directly with the evidence/approval timing
controlled: the attestation stamp is written by direct SQL (era-tolerant
— a pre-fix schema lacks the column and the approval covers nothing, the
conservative end state), the payment's block timestamp is scripted.

Done-when verbatim: after restoring a backup with an approved, unpaid
row whose payment is on the chain, the row is held, before and after the
deadline, in both lanes.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from test_refund_after_eth_5197 import (
    LOCK,
    SHOP_ETH,
    _backup_row,
    _insert_quote,
    _price,
    sell_env as _sell_env_imported,
)
from test_sell_escrow_monitor import TEST_ETH_ADDRESS, _eth_rpc_stub

from wallet_app.bridge import bridge_withdraw_monitor as wdm
from wallet_app.bridge import sell_escrow_settlement as ses
from wallet_app.bridge.bridge_db import _connect_db, get_sell_lock_by_ait_tx_hash
from wallet_app.bridge import bridge_release_gate as rg

sell_env = _sell_env_imported

PAY_HASH = "0x" + "cd" * 32
NOW = int(time.time())
APPROVAL_EPOCH = NOW - 3600  # operator cleared one hour ago


def _iso(epoch: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _payment_tx(value: int, tx_hash: str = PAY_HASH) -> dict:
    return {"hash": tx_hash, "from": TEST_ETH_ADDRESS, "to": SHOP_ETH, "value": hex(value), "nonce": hex(3)}


def _wire_scan_blocks(sell_env, monkeypatch) -> None:
    """Re-wire the eth rpc with the scripted-block surface — the 5197
    pattern: scan evidence lives in state["eth_blocks"]."""
    monkeypatch.setattr(
        wdm,
        "_eth_rpc",
        _eth_rpc_stub(receipts=sell_env["receipts"], nonces=sell_env["nonces"], blocks=sell_env["eth_blocks"]),
    )


def _write_approval(*, scan_at_epoch: int | None = APPROVAL_EPOCH, legacy: bool = False) -> None:
    """operator_cleared plus the attestation stamp — era-tolerant: a
    pre-fix schema lacks first_release_scan_at and the write no-ops,
    leaving the approval timestamp-less (the legacy shape)."""
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET first_release_scan = 'operator_cleared' WHERE ait_tx_hash = ?",
        (LOCK,),
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_sell_locks)")}
    if "first_release_scan_at" in cols and not legacy:
        conn.execute(
            "UPDATE bridge_sell_locks SET first_release_scan_at = ? WHERE ait_tx_hash = ?",
            (_iso(scan_at_epoch), LOCK),
        )
    conn.commit()
    conn.close()


def _seed_release_row(sell_env) -> dict:
    """An approved, unpaid pre-release row — the restored-backup shape:
    priced, locked, scan-cleared, no eth leg recorded."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price, hours=1)
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET eth_amount = ?, locked_height = 900 WHERE ait_tx_hash = ?",
        (str(price), LOCK),
    )
    conn.commit()
    conn.close()
    return get_sell_lock_by_ait_tx_hash(LOCK)


def _script_payment(sell_env, *, epoch: int, block: int = 499) -> None:
    """The sealed payment on the ETH chain at a controlled time."""
    price = _price()
    sell_env["eth_blocks"][block] = {
        "timestamp": epoch,
        "transactions": [_payment_tx(value=int(price * Decimal(10**18)))],
    }
    sell_env["receipts"][PAY_HASH] = {"status": "0x1", "blockNumber": hex(block)}


def _script_lock_block(monkeypatch, *, epoch: int) -> None:
    """The AIT-chain lock block timestamp — the scan horizon anchor."""

    async def _lock_block(height: int) -> dict:
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": _iso(epoch)}

    monkeypatch.setattr(ses, "_fetch_block_by_height", _lock_block)
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _lock_block)


# ------------------------------------------------- sell lane, release gate


@pytest.mark.asyncio
async def test_p1_release_evidence_after_approval_holds(sell_env, monkeypatch):
    """The audit's core case, before the deadline: the payment sealed
    AFTER the attestation — the operator never saw it, it cannot be
    covered. The restored row must hold, never pay again."""
    _seed_release_row(sell_env)
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    _script_payment(sell_env, epoch=APPROVAL_EPOCH + 600)  # after the approval

    price = _price()
    with pytest.raises(rg.ReserveHeldError) as exc_info:
        await rg._sell_first_release_restore_gate(row, price)
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] == "needs_review_sweep", (
        f"evidence sealed after the attestation must hold machine-terminal, got {fresh['status']} "
        f"(exc {exc_info.value!r}) — the approval switched the payment check off"
    )


@pytest.mark.asyncio
async def test_p2_release_evidence_before_approval_is_covered(sell_env, monkeypatch):
    """Control: the payment sealed BEFORE the attestation — exactly what
    the operator looked at and cleared. The release path proceeds: the
    gate returns without holding."""
    _seed_release_row(sell_env)
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    _script_payment(sell_env, epoch=APPROVAL_EPOCH - 600)  # before the approval

    price = _price()
    await rg._sell_first_release_restore_gate(row, price)  # must not raise
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] != "needs_review_sweep", (
        f"covered evidence must not re-hold an approved row, got {fresh['status']}: {fresh.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p3_legacy_approval_without_timestamp_covers_nothing(sell_env, monkeypatch):
    """A pre-fix backup carries operator_cleared with no attestation
    stamp. Concrete evidence can never be attributed to what the operator
    saw — the conservative direction: it holds."""
    _seed_release_row(sell_env)
    _write_approval(legacy=True)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    _script_payment(sell_env, epoch=APPROVAL_EPOCH - 600)  # even before-time evidence

    price = _price()
    with pytest.raises(rg.ReserveHeldError):
        await rg._sell_first_release_restore_gate(row, price)
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] == "needs_review_sweep", (
        f"a timestamp-less approval must cover no concrete evidence, got {fresh['status']}"
    )


@pytest.mark.asyncio
async def test_p4_unapproved_evidence_holds_unchanged(sell_env, monkeypatch):
    """Control: no approval at all — scan evidence holds exactly as
    before, both directions of the approval logic."""
    row = _seed_release_row(sell_env)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    _script_payment(sell_env, epoch=NOW - 600)

    price = _price()
    with pytest.raises(rg.ReserveHeldError):
        await rg._sell_first_release_restore_gate(row, price)
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] == "needs_review_sweep", f"unapproved scan evidence must hold, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p5_clean_scan_approved_proceeds(sell_env, monkeypatch):
    """Control: approved and the chain is clean — the release path
    proceeds; the scan running changes nothing."""
    _seed_release_row(sell_env)
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)

    price = _price()
    await rg._sell_first_release_restore_gate(row, price)  # must not raise
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] != "needs_review_sweep", f"clean scan must never hold, got {fresh['status']}"


# -------------------------------------------------- sell lane, refund gate


def _seed_refund_row() -> dict:
    """A deadline-passed approved unpaid row — the refund-decision shape."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price, hours=200)
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET eth_amount = ? WHERE ait_tx_hash = ?",
        (str(price), LOCK),
    )
    conn.commit()
    conn.close()
    return get_sell_lock_by_ait_tx_hash(LOCK)


@pytest.mark.asyncio
async def test_p6_refund_evidence_after_approval_holds(sell_env, monkeypatch):
    """After the deadline: the restored row is approved, the payment is
    on chain sealed after the attestation — the refund must hold, never
    pay AIT on top of the ETH."""
    _seed_refund_row()
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_payment(sell_env, epoch=APPROVAL_EPOCH + 600)

    proceed = await ses._refund_eth_payment_gate(row)
    assert proceed is False, "evidence after the attestation must block the refund"
    fresh = get_sell_lock_by_ait_tx_hash(LOCK)
    assert fresh["status"] == "needs_review_sweep", f"the refund must hold machine-terminal, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p7_refund_evidence_before_approval_is_covered(sell_env, monkeypatch):
    """Control: the payment the operator cleared predates the attestation
    — covered; the refund proceeds."""
    _seed_refund_row()
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_payment(sell_env, epoch=APPROVAL_EPOCH - 600)

    proceed = await ses._refund_eth_payment_gate(row)
    assert proceed is True, f"covered evidence must not block the approved refund — row {get_sell_lock_by_ait_tx_hash(LOCK)}"


# ------------------------------------------------------ exchange lane


@pytest.mark.asyncio
async def test_p8_exchange_release_evidence_after_approval_holds(sell_env, monkeypatch):
    """Exchange lane mirror of p1: the release gate holds on evidence
    sealed after the attestation."""
    # The exchange release gate reads the same scan primitives; drive it
    # with a row-shaped dict — it writes no sell-lane status on the
    # covered path, and raises on hold.
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    price = _price()
    _script_payment(sell_env, epoch=APPROVAL_EPOCH + 600)
    sell_env["receipts"][PAY_HASH] = {"status": "0x1", "blockNumber": hex(499)}

    row = {
        "id": "exs_test5243",
        "kind": "trade",
        "ref_id": 1,
        "first_release_scan": "operator_cleared",
        "first_release_scan_at": _iso(APPROVAL_EPOCH),
        "lock_tx_hash": "0x" + "aa" * 32,
        "seller_eth_address": SHOP_ETH,
        "locked_height": 900,
    }
    with pytest.raises(rg.ReserveHeldError):
        await rg._exchange_first_release_restore_gate(row, SHOP_ETH, price)


@pytest.mark.asyncio
async def test_p9_exchange_release_evidence_before_approval_covered(sell_env, monkeypatch):
    """Exchange control: pre-attestation evidence is covered — the gate
    returns without raising."""
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    price = _price()
    _script_payment(sell_env, epoch=APPROVAL_EPOCH - 600)

    row = {
        "id": "exs_test5243",
        "kind": "trade",
        "ref_id": 1,
        "first_release_scan": "operator_cleared",
        "first_release_scan_at": _iso(APPROVAL_EPOCH),
        "lock_tx_hash": "0x" + "aa" * 32,
        "seller_eth_address": SHOP_ETH,
        "locked_height": 900,
    }
    await rg._exchange_first_release_restore_gate(row, SHOP_ETH, price)  # must not raise


# -------------------------------------- structural no-scan shapes, release gates


@pytest.mark.asyncio
async def test_p10_release_approval_covers_missing_horizon_sell(sell_env):
    """Structural coverage, sell release lane: a row the scan can never
    evaluate (no locked_height horizon) has no scan-based protection either
    way — evidence can never be produced, so the temporal binding is moot
    and the operator's attestation is the only exit. Without coverage
    resume-release could never release such a row: the scan re-holds it on
    every pass no matter how often the operator re-approves. Control: the
    unapproved no-horizon row still holds."""
    row = {
        "ait_tx_hash": LOCK,
        "shop_eth_address": SHOP_ETH,
        "locked_height": None,
        "first_release_scan": "operator_cleared",
        "first_release_scan_at": _iso(APPROVAL_EPOCH),
    }
    await rg._sell_first_release_restore_gate(row, _price())  # must not raise

    row_unapproved = {
        "ait_tx_hash": LOCK,
        "shop_eth_address": SHOP_ETH,
        "locked_height": None,
    }
    with pytest.raises(rg.ReserveHeldError):
        await rg._sell_first_release_restore_gate(row_unapproved, _price())


@pytest.mark.asyncio
async def test_p11_release_approval_covers_missing_horizon_exchange(sell_env):
    """Structural coverage, exchange release lane: no lock_tx_hash anchor —
    same contract."""
    row = {
        "id": "exs_test5243nh",
        "kind": "trade",
        "ref_id": 1,
        "first_release_scan": "operator_cleared",
        "first_release_scan_at": _iso(APPROVAL_EPOCH),
        "lock_tx_hash": None,
        "seller_eth_address": SHOP_ETH,
    }
    await rg._exchange_first_release_restore_gate(row, SHOP_ETH, _price())  # must not raise

    row_unapproved = {
        "id": "exs_test5243nh2",
        "kind": "trade",
        "ref_id": 2,
        "lock_tx_hash": None,
        "seller_eth_address": SHOP_ETH,
    }
    with pytest.raises(rg.ReserveHeldError):
        await rg._exchange_first_release_restore_gate(row_unapproved, SHOP_ETH, _price())


# ------------------------------- boundary strictness + cap_hit coverage


@pytest.mark.asyncio
async def test_p12_evidence_at_exact_attestation_instant_holds(sell_env, monkeypatch):
    """The boundary is strict: evidence sealed AT the attestation instant
    cannot be proven to be what the operator looked at — the operator's
    review and the sealing are simultaneous, so coverage requires strictly
    before. At-or-after holds. This pins the inequality direction: a
    coverage weakened to inclusive must die here."""
    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    row = _seed_release_row(sell_env)
    _write_approval()
    _script_payment(sell_env, epoch=APPROVAL_EPOCH)  # exactly the attestation instant
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    with pytest.raises(rg.ReserveHeldError):
        await rg._sell_first_release_restore_gate(row, _price())


@pytest.mark.asyncio
async def test_p13_approved_cap_hit_proceeds_unapproved_holds(sell_env, monkeypatch):
    """cap_hit is the pure uncertainty the attestation exists for: the scan
    could not reach the horizon, the operator checked the evidence out of
    band, the clearance releases the row. The unapproved cap_hit still
    holds — nothing else about the verdict changes."""
    from wallet_app.bridge import bridge_withdraw_shared as bws

    _wire_scan_blocks(sell_env, monkeypatch)
    _script_lock_block(monkeypatch, epoch=NOW - 10800)
    # scan cap tiny, every in-window block newer than the horizon and empty
    # — the scan exhausts the cap without reaching the horizon: cap_hit.
    monkeypatch.setattr(bws, "_FIRST_RELEASE_SCAN_MAX_BLOCKS", 5)
    for num in range(496, 500):
        sell_env["eth_blocks"][num] = {"timestamp": NOW - 100, "transactions": []}
    sell_env["eth_blocks"][499] = {"timestamp": NOW - 100, "transactions": []}
    row = _seed_release_row(sell_env)
    _write_approval()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    await rg._sell_first_release_restore_gate(row, _price())  # approved cap_hit must not raise

    # control: the unapproved row holds on the same verdict. Era-tolerant:
    # the stamp column may not exist (pre-fix schema measurement).
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET first_release_scan = NULL WHERE ait_tx_hash = ?",
        (LOCK,),
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_sell_locks)")}
    if "first_release_scan_at" in cols:
        conn.execute(
            "UPDATE bridge_sell_locks SET first_release_scan_at = NULL WHERE ait_tx_hash = ?",
            (LOCK,),
        )
    conn.commit()
    conn.close()
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    with pytest.raises(rg.ReserveHeldError):
        await rg._sell_first_release_restore_gate(row, _price())


# ------------------------------- exchange lane, refund direction


def _seed_exchange_refund_row() -> dict:
    """An approved, unpaid exchange row in the refund lane — dict-driven,
    the scan-gate shape: trade kind, priced, created long enough ago that
    the scripted payment window covers it."""
    from datetime import UTC, datetime

    return {
        "id": "exs_test5243refund",
        "kind": "trade",
        "ref_id": 1,
        "seller_eth_address": SHOP_ETH,
        "eth_amount": str(_price()),
        "created_at": datetime.fromtimestamp(NOW - 10800, UTC).isoformat(),
        "first_release_scan": "operator_cleared",
        "first_release_scan_at": _iso(APPROVAL_EPOCH),
        "status": "refund_pending",
    }


@pytest.mark.asyncio
async def test_p14_exchange_refund_evidence_after_approval_holds(sell_env, monkeypatch):
    """The done-when matrix's fourth quadrant: exchange lane, after the
    deadline. The restored row is approved, the payment is on chain sealed
    after the attestation — the refund scan gate must hold, never pay AIT
    on top of the ETH the customer already has. Control: pre-attestation
    evidence is covered."""
    from types import SimpleNamespace

    from wallet_app.bridge import exchange_settlement_driver as xdr

    _wire_scan_blocks(sell_env, monkeypatch)
    cfg = SimpleNamespace()

    row = _seed_exchange_refund_row()
    _script_payment(sell_env, epoch=APPROVAL_EPOCH + 600)  # after the attestation
    held = await xdr._refund_eth_payment_scan_gate(cfg, row, "refund_pending")
    assert held is True, "evidence after the attestation must block the exchange refund"

    row = _seed_exchange_refund_row()
    sell_env["eth_blocks"].clear()
    sell_env["receipts"].clear()
    _script_payment(sell_env, epoch=APPROVAL_EPOCH - 600)  # before — covered
    held = await xdr._refund_eth_payment_scan_gate(cfg, row, "refund_pending")
    assert held is False, "covered evidence must not block the approved exchange refund"
