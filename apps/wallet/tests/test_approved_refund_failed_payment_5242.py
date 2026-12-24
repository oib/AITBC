"""#5242 AUDIT-WALLET-APPROVED-REFUND-FAILED-PAYMENT-STUCK-1 — a recorded
payment ATTEMPT is not chain truth; only a payment that may have arrived
contradicts the operator's approval.

Since #5228 the contradiction gate fires on the mere presence of
``eth_tx_hash``/``escrow_out_tx`` — but the hash is written before the
send and stays on the row when the payment fails. A provably-failed
payment moved no value: the customer has neither ETH nor AIT and the
approved refund must pay. The audit direction: let only a payment that
may have arrived contradict — the outcome machinery already decides
not_sent/sent/unknown, and only not_sent is no-evidence. The same for an
old signed refund: only one that may still seal counts, and resweep
clears the dead intent the way redrive does.

Harness: the #5228/#5197 shapes — receipts scripted per hash, the escrow
account nonce driven directly, blob rows written the way the sweep
persists them.
"""

from __future__ import annotations

import json

import pytest

from test_refund_after_eth_5197 import (
    LOCK,
    _backup_row,
    _drive as _drive_sell,
    _insert_quote,
    _price,
    _refund_broadcasts as _sell_refund_broadcasts,
    sell_env as _sell_env_imported,
)
from test_refund_after_eth_exchange_5197 import (
    _age_row,
    _drive as _drive_exchange,
    _refund_broadcasts as _exchange_refund_broadcasts,
)
from test_restore_first_release_exchange_5092 import exchange_env as _exchange_env_imported  # noqa: F401
from test_exchange_settlement_monitor import _trade_row
from test_sell_admin import admin_env as _admin_env_imported  # noqa: F401
from test_sell_escrow_monitor import SHOP_AIT

from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import _connect_db, get_sell_lock_by_ait_tx_hash, get_exchange_settlement

exchange_env = _exchange_env_imported
sell_env = _sell_env_imported
admin_env = _admin_env_imported

PAYMENT_HASH = "0x" + "dd" * 32
BLOB_NONCE = 4


def _refund_blob(*, nonce: int = BLOB_NONCE, ref: str = LOCK) -> str:
    """The shape the sweep persists: the signed refund envelope (signature
    text irrelevant — the gates read the intent fields, never verify)."""
    return json.dumps(
        {
            "to": SHOP_AIT,
            "amount": 10_000_000,
            "fee": 0,
            "nonce": nonce,
            "type": "TRANSFER",
            "payload": {"sell_ref": ref, "reason": "operator:resweep"},
            "signature": "0x" + "11" * 65,
        }
    )


def _settle_sell_row(fields: dict) -> None:
    assigns = ", ".join(f"{k} = ?" for k in fields)
    conn = _connect_db()
    conn.execute(f"UPDATE bridge_sell_locks SET {assigns} WHERE ait_tx_hash = ?", (*fields.values(), LOCK))
    conn.commit()
    conn.close()


def _settle_exchange_row(fields: dict) -> None:
    assigns = ", ".join(f"{k} = ?" for k in fields)
    conn = _connect_db()
    conn.execute(f"UPDATE exchange_settlements SET {assigns} WHERE kind = 'trade' AND ref_id = 1", (*fields.values(),))
    conn.commit()
    conn.close()


def _approve_and_unhold_sell() -> None:
    _settle_sell_row({"first_release_scan": "operator_cleared", "status": "locked", "error": None})


def _approve_and_unhold_exchange() -> None:
    _settle_exchange_row({"first_release_scan": "operator_cleared", "status": "refund_pending", "error": None})


def _seed_sell_refund_row(*, eth_fields: dict | None = None, blob: bool = False) -> None:
    """A priced sale aged past its deadline, carrying the scan-held shape —
    plus optionally the recorded payment attempt and/or a persisted refund
    intent."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    fields: dict = {"eth_amount": price}
    if eth_fields:
        fields.update(eth_fields)
    if blob:
        fields["escrow_out_tx"] = _refund_blob()
        fields["escrow_out_nonce"] = BLOB_NONCE
    _settle_sell_row(fields)


# ---------------------------------------------------------------- sell lane


@pytest.mark.asyncio
async def test_p1_failed_payment_approved_refunds_exactly_once(sell_env):
    """The audit's core case: the payment reverted on chain (status-0
    receipt — never ambiguous). The customer has neither ETH nor AIT; the
    approved refund must pay exactly once, not hold forever."""
    _seed_sell_refund_row(eth_fields={"eth_tx_hash": PAYMENT_HASH, "release_nonce": 3})
    sell_env["receipts"][PAYMENT_HASH] = {"status": "0x0", "blockNumber": hex(100)}
    _approve_and_unhold_sell()

    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert len(sends) == 1, (
        f"a provably-failed payment must not contradict the approval — row {row}, error {row.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p2_sealed_payment_still_contradicts(sell_env):
    """Control: the payment receipt is a success — value moved. The
    approval never covers recorded chain truth: held, machine-terminal."""
    _seed_sell_refund_row(eth_fields={"eth_tx_hash": PAYMENT_HASH, "release_nonce": 3})
    sell_env["receipts"][PAYMENT_HASH] = {"status": "0x1", "blockNumber": hex(100)}
    sell_env["chain_height"] = 1000 + 500  # depth satisfied
    _approve_and_unhold_sell()

    await _drive_sell(sell_env)
    assert _sell_refund_broadcasts(sell_env) == [], "a payment that arrived must block the refund forever"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"the contradiction must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p3_unknown_payment_outcome_still_contradicts(sell_env):
    """Control: no receipt anywhere, no second endpoint — the outcome is
    unknown, and unknown is never evidence the value never moved."""
    _seed_sell_refund_row(eth_fields={"eth_tx_hash": PAYMENT_HASH, "release_nonce": 3})
    _approve_and_unhold_sell()

    await _drive_sell(sell_env)
    assert _sell_refund_broadcasts(sell_env) == [], "an unverifiable payment must block the refund"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"unknown outcome must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p4_dead_refund_blob_does_not_contradict(sell_env):
    """The refund was signed and sent but lost its slot — the escrow
    account nonce moved past the blob's nonce and no matching outflow
    sealed. The dead envelope is evidence of nothing: the approved refund
    signs fresh and pays exactly once."""
    _seed_sell_refund_row(blob=True)
    sell_env["escrow_nonce"] = BLOB_NONCE + 1  # foreign tx consumed the slot
    _approve_and_unhold_sell()

    sell_env["transfers"] = []
    await sellmon.poll_sells_once()
    sends = _sell_refund_broadcasts(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert len(sends) == 1, f"a dead refund envelope must not contradict — row {row}, error {row.get('error')!r}"


@pytest.mark.asyncio
async def test_p5_live_refund_blob_still_contradicts(sell_env):
    """Control: the blob's nonce is still free — the signed refund may
    seal at any time. Re-signing on top would double-pay: held."""
    _seed_sell_refund_row(blob=True)
    sell_env["escrow_nonce"] = BLOB_NONCE  # slot still open
    _approve_and_unhold_sell()

    sell_env["transfers"] = []
    await sellmon.poll_sells_once()
    assert _sell_refund_broadcasts(sell_env) == [], "a live refund envelope must block a second sweep"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"live blob must hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p6_sealed_refund_blob_still_contradicts(sell_env):
    """Control: the blob itself sealed — the AIT already left for the
    customer. That is real chain truth, the exact evidence the
    contradiction exists for: held machine-terminal."""
    _seed_sell_refund_row(blob=True)
    sell_env["escrow_nonce"] = BLOB_NONCE + 1
    sell_env["transfers"] = [
        {
            "sender": sell_env["escrow"],
            "to": SHOP_AIT,
            "recipient": SHOP_AIT,
            "amount": 10_000_000,
            "value": 10_000_000,
            "nonce": BLOB_NONCE,
            "block_height": 700,
            "status": "confirmed",
            "payload": {"sell_ref": LOCK},
            "tx_hash": "0x" + "ab" * 32,
        }
    ]
    _approve_and_unhold_sell()

    await sellmon.poll_sells_once()
    assert _sell_refund_broadcasts(sell_env) == [], "a sealed refund must never be signed again"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"sealed refund must hold, got {row['status']}"


# ------------------------------------------------------- resweep command


def test_p11_resweep_clears_dead_intent_on_approved_row(admin_env):
    """Done-when verbatim: a lost refund transaction can be sent again with
    resweep on an approved row. The operator attests --scan-evidence-checked
    with the resweep; the dead envelope must LEAVE the row — kept, it made
    the refund-time gate read a contradiction off dead paper forever, and
    the approved refund could never sign."""
    from test_sell_admin import LOCK_HASH as ADMIN_LOCK
    from test_sell_admin import _run as _admin_run
    from test_sell_admin import _sweep_review_lock

    _sweep_review_lock(lane="refund", nonce=BLOB_NONCE)
    admin_env["escrow_nonce"] = BLOB_NONCE + 1  # foreign tx consumed the slot
    rc = _admin_run(
        admin_env,
        [
            "resweep",
            ADMIN_LOCK,
            "--lane",
            "refund",
            "--confirm",
            "--note",
            "refund lost its slot",
            "--scan-evidence-checked",
        ],
    )
    assert rc == 0, "resweep on a dead refund intent must succeed"
    row = get_sell_lock_by_ait_tx_hash(ADMIN_LOCK)
    assert row["status"] == "refund_pending", f"refund lane must re-enter, got {row['status']}"
    assert row["escrow_out_tx"] is None, (
        f"the dead envelope must leave the row — kept, the gate contradicts on it forever: {row['escrow_out_tx']!r}"
    )
    assert row["escrow_out_nonce"] is None, "the dead nonce leaves with the envelope"
    assert row["first_release_scan"] == "operator_cleared", "the attestation persists"


# ------------------------------------------------------------ exchange lane


@pytest.mark.asyncio
async def test_p7_failed_payment_approved_refunds_exactly_once_exchange(exchange_env):
    """Exchange lane mirror of p1: reverted payment, approved row — pays."""
    row = _trade_row()
    _age_row()
    _settle_exchange_row({"eth_tx_hash": PAYMENT_HASH, "release_nonce": 3})
    exchange_env["receipts"][PAYMENT_HASH] = {"status": "0x0", "blockNumber": hex(100)}
    _approve_and_unhold_exchange()

    await _drive_exchange(exchange_env, row)
    sends = _exchange_refund_broadcasts(exchange_env)
    fresh = get_exchange_settlement("trade", 1)
    assert len(sends) == 1, (
        f"exchange: a provably-failed payment must not contradict — row {fresh}, error {fresh.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p8_dead_refund_blob_does_not_contradict_exchange(exchange_env):
    """Exchange lane mirror of p4: slot-lost refund envelope, approved —
    signs fresh exactly once."""
    row = _trade_row()
    _age_row()
    _settle_exchange_row(
        {
            "escrow_out_tx": _refund_blob(ref="1"),
            "escrow_out_nonce": BLOB_NONCE,
        }
    )
    exchange_env["escrow_nonce"] = BLOB_NONCE + 1
    _approve_and_unhold_exchange()

    await _drive_exchange(exchange_env, row)
    sends = _exchange_refund_broadcasts(exchange_env)
    fresh = get_exchange_settlement("trade", 1)
    assert len(sends) == 1, f"exchange: a dead refund envelope must not contradict — row {fresh}, error {fresh.get('error')!r}"


@pytest.mark.asyncio
async def test_p9_unknown_outcome_still_contradicts_exchange(exchange_env):
    """Exchange control: unverifiable payment outcome — held."""
    row = _trade_row()
    _age_row()
    _settle_exchange_row({"eth_tx_hash": PAYMENT_HASH, "release_nonce": 3})
    _approve_and_unhold_exchange()

    await _drive_exchange(exchange_env, row)
    assert _exchange_refund_broadcasts(exchange_env) == [], "exchange: unknown outcome must block"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"exchange: unknown must hold, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p10_live_refund_blob_still_contradicts_exchange(exchange_env):
    """Exchange control: the signed refund may still seal — held."""
    row = _trade_row()
    _age_row()
    _settle_exchange_row(
        {
            "escrow_out_tx": _refund_blob(ref="1"),
            "escrow_out_nonce": BLOB_NONCE,
        }
    )
    exchange_env["escrow_nonce"] = BLOB_NONCE
    _approve_and_unhold_exchange()

    await _drive_exchange(exchange_env, row)
    assert _exchange_refund_broadcasts(exchange_env) == [], "exchange: live blob must block"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"exchange: live blob must hold, got {fresh['status']}"
