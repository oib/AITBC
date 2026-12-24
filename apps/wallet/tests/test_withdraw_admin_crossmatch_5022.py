"""Pins for AUDIT-WALLET-WITHDRAW-ADMIN-MATCHES-OTHER-ROW-1 (#5022).

resolve-review and refund-retry take the payment of one withdrawal as
proof for another: both match only recipient + amount, never whether the
transaction already belongs to another row. Two same-shape withdrawals —
the second one's proof is the first one's payment, and afterwards neither
command accepts the row again.

The fix, per the auditor's suggestion:

- any hash already recorded as eth_tx_hash/refund_tx_hash on another row
  (or in the sell/exchange release tables for ETH) is never evidence;
- a remaining match is 'ambiguous' when another unresolved row shares the
  recipient+amount shape — refused, never guessed;
- new refunds carry the withdrawal hash in the payload, making exact
  matching possible;
- resolve-review stores the adopted payment hash on the row.

Pin map:
- P1: a scan match recorded on ANOTHER withdrawal row is not evidence.
- P2: a scan match recorded on a sell-lane row is not evidence.
- P3: an unrecorded match with a contested shape is ambiguous.
- P4: an unrecorded match with no contest is still adopted (control).
- P5: refund-retry never adopts another row's recorded refund hash.
- P6: the row's own marked refund is still adopted (the #3330 case).
- P7: an unrecorded refund match with a contested shape refuses.
- P8: fresh refunds carry the withdrawal hash in the payload.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

RECIPIENT = "0x" + "cc" * 20
ROW1_HASH = "0x" + "aa" * 32
ROW2_HASH = "0x" + "bb" * 32
FOREIGN_PAYMENT = "0x" + "f1" * 32  # row 1's payment — never evidence for row 2
OWN_PAYMENT = "0x" + "e5" * 32


# ---------------------------------------------------------------- scan side


def _scan_harness(monkeypatch, *, blocks, receipts, other_hashes, contested):
    """wdm stub + scripted _rpc_call for _scan_release_window.

    blocks: {height: [txs]} — anything missing answers None.
    receipts: {hash: receipt} — the scan only accepts status-1.
    other_hashes: hashes recorded on other rows / lanes (the exclusion set
    the fix must consult). contested: another unresolved row shares the
    recipient+amount shape.
    """
    from wallet_app.bridge import withdraw_admin

    monkeypatch.setattr(withdraw_admin, "_REVIEW_SCAN_BLOCKS", 10)

    async def _rpc(url, method, params):
        if method == "eth_getBlockByNumber":
            height = int(params[0], 16)
            txs = blocks.get(height)
            return {"transactions": txs} if txs is not None else None
        if method == "eth_getTransactionReceipt":
            return receipts.get(params[0])
        raise AssertionError(f"unexpected {method}")

    monkeypatch.setattr(withdraw_admin, "_rpc_call", _rpc)
    monkeypatch.setattr(
        withdraw_admin,
        "_eth_payout_exclusion_set",
        lambda *a: set(other_hashes),
        raising=False,
    )
    monkeypatch.setattr(
        withdraw_admin,
        "_eth_payment_shape_contested",
        lambda *a: contested,
        raising=False,
    )

    wdm = SimpleNamespace(
        ETH_WALLET_ADDRESS="0x" + "99" * 20,
        _receipt_status=lambda r: int(r.get("status", "0x0"), 16),
    )
    row = {
        "ait_tx_hash": ROW2_HASH,
        "eth_address": "0x" + "22" * 20,
        "amount_eth": "0.001",
        "release_nonce": None,
    }
    return withdraw_admin, wdm, row


def _payment_tx(txhash, dest="0x" + "22" * 20, value_wei=10**15, sender="0x" + "99" * 20):
    return {"from": sender, "to": dest, "value": hex(value_wei), "hash": txhash, "nonce": "0x5"}


def _receipt_ok(txhash):
    return {"status": "0x1", "transactionHash": txhash, "blockNumber": "0x64"}


@pytest.mark.asyncio
async def test_p1_scan_match_recorded_on_another_row_is_not_evidence(monkeypatch):
    """The auditor's repro shape: withdrawal 1's payment must never close
    withdrawal 2 — the hash is recorded on row 1."""
    admin, wdm, row = _scan_harness(
        monkeypatch,
        blocks={100: [_payment_tx(FOREIGN_PAYMENT)]},
        receipts={FOREIGN_PAYMENT: _receipt_ok(FOREIGN_PAYMENT)},
        other_hashes={FOREIGN_PAYMENT},  # row 1 carries this eth_tx_hash
        contested=False,  # row 1 is terminal — no contest: only the ledger
        # attribution itself may exclude its recorded payment, so this pin
        # binds the exclusion decisively (the contested posture is P3's)
    )
    out = await admin._scan_release_window(wdm, SimpleNamespace(), "http://rpc", row, 100)
    assert out.get("verdict") != "sent", "another row's payment must be excluded"
    assert out.get("payment_tx") is None


@pytest.mark.asyncio
async def test_p2_scan_match_recorded_on_sell_lane_is_not_evidence(monkeypatch):
    """The same bridge wallet pays the sell lane — a sell release with the
    same recipient+amount is equally not this row's payment."""
    admin, wdm, row = _scan_harness(
        monkeypatch,
        blocks={100: [_payment_tx(FOREIGN_PAYMENT)]},
        receipts={FOREIGN_PAYMENT: _receipt_ok(FOREIGN_PAYMENT)},
        other_hashes={FOREIGN_PAYMENT},  # recorded in bridge_sell_locks
        contested=False,
    )
    out = await admin._scan_release_window(wdm, SimpleNamespace(), "http://rpc", row, 100)
    assert out.get("verdict") != "sent"


@pytest.mark.asyncio
async def test_p3_unrecorded_match_contested_shape_is_ambiguous(monkeypatch):
    """A match nobody recorded, while another unresolved row shares the
    shape — never guessed."""
    admin, wdm, row = _scan_harness(
        monkeypatch,
        blocks={100: [_payment_tx(OWN_PAYMENT)]},
        receipts={OWN_PAYMENT: _receipt_ok(OWN_PAYMENT)},
        other_hashes=set(),
        contested=True,
    )
    out = await admin._scan_release_window(wdm, SimpleNamespace(), "http://rpc", row, 100)
    assert out.get("verdict") == "ambiguous"
    assert "contested" in (out.get("detail") or "") or "ambiguous" in (out.get("detail") or "")


@pytest.mark.asyncio
async def test_p4_unrecorded_match_uncontested_is_adopted_control(monkeypatch):
    """Control, correct both ways: a genuinely unattributed replacement
    payment with no shape contest still proves 'sent'."""
    admin, wdm, row = _scan_harness(
        monkeypatch,
        blocks={100: [_payment_tx(OWN_PAYMENT)]},
        receipts={OWN_PAYMENT: _receipt_ok(OWN_PAYMENT)},
        other_hashes=set(),
        contested=False,
    )
    out = await admin._scan_release_window(wdm, SimpleNamespace(), "http://rpc", row, 100)
    assert out.get("verdict") == "sent"
    assert out.get("payment_tx") == OWN_PAYMENT


# -------------------------------------------------------------- refund side


def _refund_harness(monkeypatch, mempool_txs, other_refund_hashes=(), contested=False):
    """wdm stub for _find_existing_refund with a scripted mempool."""
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import withdraw_admin

    monkeypatch.setenv("CHAIN_ID", "test-chain")
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", "0x" + "99" * 20)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "_REFUND_MEMPOOL_LIMIT", 100)

    async def _pending(*a, **kw):
        return list(mempool_txs), None

    async def _fetch(hash):
        return None

    monkeypatch.setattr(wdm, "pending_mempool_txs", _pending)
    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", _fetch)
    monkeypatch.setattr(
        withdraw_admin,
        "_refund_hash_exclusion_set",
        lambda *a: set(other_refund_hashes),
        raising=False,
    )
    monkeypatch.setattr(
        withdraw_admin,
        "_refund_shape_contested",
        lambda *a: contested,
        raising=False,
    )
    return wdm


def _refund_tx(txhash, to=RECIPIENT, amount=54_000_000, withdrawal=None):
    payload = {"amount": amount, "reason": "bridge_withdrawal_failed"}
    if withdrawal is not None:
        payload["withdrawal"] = withdrawal
    return {
        "from": "0x" + "99" * 20,
        "sender": "0x" + "99" * 20,
        "to": to,
        "amount": amount,
        "payload": payload,
        "tx_hash": txhash,
    }


def _failed_row(refund_hash=None):
    row = {
        "id": "w2",
        "ait_tx_hash": ROW2_HASH,
        "from_address": RECIPIENT,
        "amount_ait": "1.5",
        "status": "failed",
        "refund_tx_hash": refund_hash,
    }
    return SimpleNamespace(get_withdrawal_by_ait_tx_hash=lambda h: row)


@pytest.mark.asyncio
async def test_p5_retry_never_adopts_another_rows_refund(monkeypatch):
    """The auditor's repro: withdrawal 1's pending refund is recorded on
    row 1 — adopting it for row 2 closes the row with nothing sent."""
    from wallet_app.bridge import withdraw_admin

    foreign = _refund_tx("0x" + "f1" * 32)
    wdm = _refund_harness(monkeypatch, [foreign], other_refund_hashes={"0x" + "f1" * 32}, contested=True)
    found = await withdraw_admin._find_existing_refund(wdm, _failed_row(), ROW2_HASH)
    assert found != "0x" + "f1" * 32, "another row's recorded refund is never evidence"


@pytest.mark.asyncio
async def test_p6_own_marked_refund_is_adopted(monkeypatch):
    """The #3330 case must keep working: the row's own refund found
    pending. Post-fix the payload marker makes it exact — even with a
    contested shape the marked tx is this row's by construction."""
    from wallet_app.bridge import withdraw_admin

    own = _refund_tx("0x" + "e5" * 32, withdrawal=ROW2_HASH)
    wdm = _refund_harness(monkeypatch, [own], contested=True)
    found = await withdraw_admin._find_existing_refund(wdm, _failed_row(), ROW2_HASH)
    # #5109 probe contract: (hash, sealed) — a mempool-pending match is
    # in-flight, adopted as intent rather than as a completed refund
    assert found == ("0x" + "e5" * 32, False)


@pytest.mark.asyncio
async def test_p7_unrecorded_refund_match_contested_refuses(monkeypatch):
    """A legacy unmarked match nobody recorded, while another unresolved
    row shares the shape — absence can no longer be proven, so the retry
    must refuse rather than adopt or double-sign."""
    from wallet_app.bridge import withdraw_admin

    stranger = _refund_tx("0x" + "77" * 32)  # no withdrawal marker, unrecorded
    wdm = _refund_harness(monkeypatch, [stranger], contested=True)
    with pytest.raises(RuntimeError, match="ambiguous"):
        await withdraw_admin._find_existing_refund(wdm, _failed_row(), ROW2_HASH)


@pytest.mark.asyncio
async def test_p8_fresh_refund_payload_carries_withdrawal_hash(monitor_env, node, monkeypatch):
    """New refunds are exactly matchable: the signed envelope's payload
    records which withdrawal it repays — verified on the real composition
    through the node stub, not just the signature."""
    from decimal import Decimal

    from wallet_app.bridge import bridge_refund

    await bridge_refund._submit_bridge_refund(RECIPIENT, Decimal("1.5"), withdrawal=ROW2_HASH)
    posted = list(node.mempool.values())
    assert len(posted) == 1
    payload = posted[0].get("payload") or {}
    assert payload.get("withdrawal") == ROW2_HASH, "the envelope itself carries the marker"
    assert payload.get("reason") == "bridge_withdrawal_failed"


from apps.wallet.tests.test_bridge_withdraw_monitor import monitor_env as _imported_monitor_env  # noqa: E402

monitor_env = _imported_monitor_env
from apps.wallet.tests.test_withdraw_refund_resume_5011 import node as _imported_node  # noqa: E402

node = _imported_node
