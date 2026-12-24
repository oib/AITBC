"""#5228 AUDIT-WALLET-APPROVED-REFUND-HELD-AGAIN-1 — an operator-approved
refund must be paid, not held again by the same scan.

The defect: the refund-time ETH scan gates never read the operator's
stored attestation. The operator re-checks the scan evidence by hand,
approves (resume-release / redrive --scan-evidence-checked), and the next
machine pass scans again, holds again — the AIT is never returned, and in
the sell lane no command frees it. The audit direction verbatim: "When the
approval is stored for this row, it replaces the scan verdict and nothing
else. An ETH payment recorded on this same row must still block the
refund, and so must AIT that was already returned. Leave out payments
that our books already assign to another row."

Pin matrix — the audit's table verbatim, both lanes:
- every held case: approve, next pass pays exactly once
- without approval the row stays held
- a payment the books assign to another row never even holds (exclusion)
- the approval does not override same-row chain truth

Harness: the #5197 harness shapes — backup rows written directly and aged
honestly, scan evidence scripted in eth_blocks, approval written the way
the operator commands persist it.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from test_refund_after_eth_5197 import (
    LOCK,
    PAY_HASH as SELL_PAY_HASH,
    _backup_row,
    _drive as _drive_sell,
    _insert_quote,
    _price,
    _refund_broadcasts as _sell_refund_broadcasts,
    _seal_payment,
    sell_env as _sell_env_imported,
)
from test_refund_after_eth_exchange_5197 import (
    PAY_HASH as EXCHANGE_PAY_HASH,
    _age_row,
    _drive as _drive_exchange,
    _payment_tx as _exchange_payment_tx,
    _refund_broadcasts as _exchange_refund_broadcasts,
    _script_blocks,
)
from test_restore_first_release_exchange_5092 import exchange_env as _exchange_env_imported  # noqa: F401
from test_exchange_settlement_monitor import _trade_row
from test_held_sale_exit_5198 import (
    LOCK_HASH,
    _mark_scan_column,
    _run,
    _seed_scan_held,
    _x_args,
    _x_fake_drv,
    _x_fake_mon,
    _x_fake_sellmon,
    _x_by_id,
    _x_scan_held,
    admin_env as _admin_env_imported,
    xledger as _xledger_imported,
)

from wallet_app.bridge.bridge_db import _connect_db, get_sell_lock_by_ait_tx_hash
from wallet_app.bridge.bridge_db import get_exchange_settlement

exchange_env = _exchange_env_imported
sell_env = _sell_env_imported
admin_env = _admin_env_imported
xledger = _xledger_imported


def _approve_sell_row(txh: str = LOCK) -> None:
    """What the operator's approval must persist on the row — the
    established operator_cleared vocabulary. #5243 alignment: the write goes
    through the real update path so the db layer derives the attestation
    stamp exactly as the production commands do — a bare-verdict approval is
    the legacy shape and deliberately covers nothing."""
    conn = _connect_db()
    row = conn.execute("SELECT status FROM bridge_sell_locks WHERE ait_tx_hash = ?", (txh,)).fetchone()
    conn.close()
    from wallet_app.bridge.bridge_db import update_sell_lock_status

    update_sell_lock_status(txh, row[0], first_release_scan="operator_cleared", expected_statuses=None)


def _approve_exchange_row(kind: str = "trade", ref_id: int = 1) -> None:
    """#5243 alignment: through the real update path so the attestation stamp
    derives exactly as in production."""
    conn = _connect_db()
    row = conn.execute(
        "SELECT id, status FROM exchange_settlements WHERE kind = ? AND ref_id = ?",
        (kind, ref_id),
    ).fetchone()
    conn.close()
    from wallet_app.bridge.bridge_db import update_exchange_settlement

    update_exchange_settlement(row[0], row[1], first_release_scan="operator_cleared", expected_statuses=None)


def _unhold_sell_row(status: str = "locked") -> None:
    """Back to the machine-live status the approval write returns the row to
    (resume-release shape) — the scan-gate decision is what the pin measures,
    not the command write."""
    conn = _connect_db()
    conn.execute("UPDATE bridge_sell_locks SET status = ?, error = NULL WHERE ait_tx_hash = ?", (status, LOCK))
    conn.commit()
    conn.close()


def _unhold_exchange_row(status: str = "refund_pending") -> None:
    conn = _connect_db()
    conn.execute("UPDATE exchange_settlements SET status = ?, error = NULL WHERE kind = 'trade' AND ref_id = 1", (status,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- sell lane


@pytest.mark.asyncio
async def test_p1_approved_no_priced_amount_pays_exactly_once(sell_env):
    """Audit table row 1: the sale carries no priced amount — the scan
    cannot even run, the row holds. Operator approves; the next pass must
    pay exactly once instead of holding again."""
    quote_id = _insert_quote()
    _backup_row(status="locked", quote_id=quote_id)  # no eth_amount
    _seal_payment(sell_env, wei=int(_price() * Decimal(10**18)))
    await _drive_sell(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"precondition: the unapproved row holds, got {row['status']}"
    assert _sell_refund_broadcasts(sell_env) == []

    _approve_sell_row()
    _unhold_sell_row("locked")
    sell_env["ait_sends"] = []
    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    assert len(sends) == 1, (
        f"the approved refund must pay exactly once — sends {sell_env['ait_sends']}, row {get_sell_lock_by_ait_tx_hash(LOCK)}"
    )


@pytest.mark.asyncio
async def test_p2_approved_cap_hit_pays_exactly_once(sell_env):
    """Audit table row 2: sale older than the scan limit — cap_hit — held.
    Approved: pays exactly once."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="queued_reserve", quote_id=quote_id, eth_amount=price, hours=200)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    await _drive_sell(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"precondition: held, got {row['status']}"

    _approve_sell_row()
    _unhold_sell_row("locked")
    sell_env["ait_sends"] = []
    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    assert len(sends) == 1, f"approved cap_hit refund must pay exactly once — row {get_sell_lock_by_ait_tx_hash(LOCK)}"


@pytest.mark.asyncio
async def test_p3_approved_foreign_match_pays_exactly_once(sell_env):
    """Audit table row 3: another payment with the same amount to the same
    address exists — held. The operator re-checks: it is not this sale's
    payment. Approved: pays exactly once."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    await _drive_sell(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"precondition: held, got {row['status']}"

    _approve_sell_row()
    _unhold_sell_row("locked")
    sell_env["ait_sends"] = []
    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    assert len(sends) == 1, f"approved match refund must pay exactly once — row {get_sell_lock_by_ait_tx_hash(LOCK)}"


@pytest.mark.asyncio
async def test_p4_books_assigned_payment_never_holds(sell_env):
    """Audit table row 4 / the exclusion direction: the matching payment is
    already attributed in our books to ANOTHER sale — explained, never
    evidence. The scan must leave it out: the refund proceeds with no
    approval at all."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    # the books attribute the payment hash to ANOTHER settled sale
    _backup_row(status="refunded", quote_id=quote_id, eth_amount=price, txh="0x" + "ee" * 32)
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET eth_tx_hash = ? WHERE ait_tx_hash = ?",
        (SELL_PAY_HASH, "0x" + "ee" * 32),
    )
    conn.commit()
    conn.close()
    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] != "needs_review_sweep" or sends, (
        f"a books-assigned payment must not hold the refund — row {row}, error {row.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p5_unapproved_row_stays_held(sell_env):
    """Control: no approval — the held row must stay held, never pay."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    await _drive_sell(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep"
    _unhold_sell_row("locked")  # status reset WITHOUT the attestation — the scan must re-hold
    sell_env["ait_sends"] = []
    await _drive_sell(sell_env)
    assert _sell_refund_broadcasts(sell_env) == [], "without the approval the refund must never sign"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"unapproved row must re-hold, got {row['status']}"


@pytest.mark.asyncio
async def test_p6_approval_does_not_override_same_row_payment(sell_env):
    """The audit's exception: the approval replaces the scan verdict and
    nothing else — an ETH payment recorded on THIS row must still block
    the refund."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    conn = _connect_db()
    conn.execute(
        "UPDATE bridge_sell_locks SET eth_tx_hash = ?, first_release_scan = 'operator_cleared' WHERE ait_tx_hash = ?",
        ("0x" + "dd" * 32, LOCK),
    )
    conn.commit()
    conn.close()
    await _drive_sell(sell_env)
    assert _sell_refund_broadcasts(sell_env) == [], (
        f"DOUBLE COMPENSATION — the approval overrode a same-row recorded payment: {_sell_refund_broadcasts(sell_env)}"
    )
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", (
        f"the contradiction must hold machine-terminal, got {row['status']} — "
        "a silent non-payment here means the gate died instead of deciding"
    )
    assert "chain evidence" in str(row.get("error") or ""), f"the hold must name the contradiction, got {row.get('error')!r}"


# ------------------------------------------------------------ exchange lane


@pytest.mark.asyncio
async def test_p7_approved_match_pays_exactly_once_exchange(exchange_env, monkeypatch):
    """Exchange lane, audit table row 3: sealed exact-match payment — held.
    Approved: the next pass pays exactly once."""
    row = _trade_row()
    _age_row()
    blocks = {499: {"transactions": [_exchange_payment_tx()]}}
    exchange_env["receipts"][EXCHANGE_PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive_exchange(exchange_env, row)
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"precondition: held, got {fresh['status']}"

    _approve_exchange_row()
    _unhold_exchange_row()
    exchange_env["ait_sends"] = []
    await _drive_exchange(exchange_env, row)
    sends = _exchange_refund_broadcasts(exchange_env)
    assert len(sends) == 1, (
        f"the approved exchange refund must pay exactly once — sends {exchange_env['ait_sends']}, "
        f"row {get_exchange_settlement('trade', 1)}"
    )


@pytest.mark.asyncio
async def test_p8_books_assigned_payment_never_holds_exchange(exchange_env, monkeypatch):
    """Exchange lane exclusion: the payment hash is already attributed to
    another exchange row — explained, never evidence; no approval needed."""
    row = _trade_row()
    _age_row()
    blocks = {499: {"transactions": [_exchange_payment_tx()]}}
    exchange_env["receipts"][EXCHANGE_PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    _trade_row(ref_id=2)
    conn = _connect_db()
    conn.execute(
        "UPDATE exchange_settlements SET eth_tx_hash = ? WHERE kind = 'trade' AND ref_id = 2",
        (EXCHANGE_PAY_HASH,),
    )
    conn.commit()
    conn.close()
    await _drive_exchange(exchange_env, row)
    fresh = get_exchange_settlement("trade", 1)
    sends = _exchange_refund_broadcasts(exchange_env)
    assert fresh["status"] != "needs_review_sweep" or sends, (
        f"a books-assigned payment must not hold the exchange refund — row {fresh}, error {fresh.get('error')!r}"
    )


@pytest.mark.asyncio
async def test_p9_unapproved_row_stays_held_exchange(exchange_env, monkeypatch):
    """Exchange control: without the approval the row re-holds, never pays."""
    row = _trade_row()
    _age_row()
    blocks = {499: {"transactions": [_exchange_payment_tx()]}}
    exchange_env["receipts"][EXCHANGE_PAY_HASH] = {"status": "0x1"}
    _script_blocks(exchange_env, monkeypatch, blocks)
    await _drive_exchange(exchange_env, row)
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep"
    _unhold_exchange_row()
    exchange_env["ait_sends"] = []
    await _drive_exchange(exchange_env, row)
    assert _exchange_refund_broadcasts(exchange_env) == [], "without approval the exchange refund must never sign"
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", f"unapproved must re-hold, got {fresh['status']}"


@pytest.mark.asyncio
async def test_p10_approval_does_not_override_same_row_payment_exchange(exchange_env):
    """The audit's exception, exchange lane: a recorded ETH leg on THIS row
    still blocks the refund despite the stored approval."""
    row = _trade_row()
    _age_row()
    conn = _connect_db()
    conn.execute(
        "UPDATE exchange_settlements SET eth_tx_hash = ?, first_release_scan = 'operator_cleared' "
        "WHERE kind = 'trade' AND ref_id = 1",
        ("0x" + "dd" * 32,),
    )
    conn.commit()
    conn.close()
    await _drive_exchange(exchange_env, row)
    assert _exchange_refund_broadcasts(exchange_env) == [], (
        "DOUBLE COMPENSATION — the approval overrode a same-row recorded payment"
    )
    fresh = get_exchange_settlement("trade", 1)
    assert fresh["status"] == "needs_review_sweep", (
        f"the contradiction must hold machine-terminal, got {fresh['status']} — "
        "a silent non-payment here means the gate died instead of deciding"
    )
    assert "chain evidence" in str(fresh.get("error") or ""), (
        f"the hold must name the contradiction, got {fresh.get('error')!r}"
    )


# ------------------------------------------------------ approval persistence


def test_p11_sell_resweep_persists_the_attestation(admin_env, capsys):
    """The audit's core complaint, sell lane: the approval must be STORED —
    a refund-direction resweep admitted on --scan-evidence-checked writes
    operator_cleared durably, or the machine re-holds the row next pass."""
    _seed_scan_held()
    _mark_scan_column(LOCK_HASH, "match")
    rc = _run(
        admin_env,
        ["resweep", LOCK_HASH, "--lane", "refund", "--scan-evidence-checked", "--confirm", "--note", "evidence is unrelated"],
    )
    out = capsys.readouterr().out
    assert rc == 0, f"precondition: the attested resweep proceeds: {out}"
    row = get_sell_lock_by_ait_tx_hash(LOCK_HASH)
    assert row.get("first_release_scan") == "operator_cleared", (
        f"the approval must persist on the row — first_release_scan={row.get('first_release_scan')!r} "
        "means the refund-time scan re-holds it next pass (the audit's defect verbatim)"
    )


def test_p12_exchange_redrive_persists_the_attestation(xledger, capsys):
    """Exchange lane, same demand: redrive --lane refund admitted on the
    attestation writes operator_cleared durably."""
    import asyncio

    from wallet_app.bridge import exchange_settlement_admin as xadmin
    from wallet_app.bridge import bridge_db

    sid = _x_scan_held(error="first-release restore scan verdict cap_hit; held for operator reconciliation")
    rc = asyncio.run(
        xadmin._cmd_redrive(
            bridge_db,
            _x_fake_mon(),
            _x_fake_drv(),
            _x_fake_sellmon(8),
            _x_args(ref=sid, lane="refund", confirm=True, note="checked", scan_evidence_checked=True),
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, f"precondition: the attested redrive proceeds: {out}"
    row = _x_by_id(sid)
    assert row.get("first_release_scan") == "operator_cleared", (
        f"the approval must persist on the row — first_release_scan={row.get('first_release_scan')!r}"
    )


@pytest.mark.asyncio
async def test_p13_end_to_end_sell_attested_resweep_then_pass_pays(sell_env):
    """The audit's repro end to end, sell lane: held, approved through the
    real command write shape (attestation on the row), the machine's very
    next pass pays exactly once instead of holding again."""
    quote_id = _insert_quote()
    price = _price()
    _backup_row(status="locked", quote_id=quote_id, eth_amount=price)
    _seal_payment(sell_env, wei=int(price * Decimal(10**18)))
    await _drive_sell(sell_env)
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] == "needs_review_sweep", f"precondition: held, got {row['status']}"
    # the operator's attested resweep persists the clearance and returns the
    # row to the refund lane. #5243 alignment: through the real update path
    # — the db layer derives the attestation stamp exactly as the resweep
    # command's write does, and the payment this scan found sealed BEFORE
    # the attestation is precisely what the operator's clearance covers.
    from wallet_app.bridge.bridge_db import update_sell_lock_status

    update_sell_lock_status(
        LOCK,
        "refund_pending",
        first_release_scan="operator_cleared",
        clear_error=True,
        expected_statuses=None,
    )
    sell_env["ait_sends"] = []
    await _drive_sell(sell_env)
    sends = _sell_refund_broadcasts(sell_env)
    assert len(sends) == 1, f"the approved refund must pay exactly once — row {get_sell_lock_by_ait_tx_hash(LOCK)}"
    row = get_sell_lock_by_ait_tx_hash(LOCK)
    assert row["status"] != "needs_review_sweep", f"must not re-hold: {row['status']} — {row.get('error')!r}"
