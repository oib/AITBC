"""#3372 pins — the exchange admin's sweep-reason sets derive from the
driver's write vocabulary (settle_fee added, never-written statuses
dropped), and the never-generated 'needs_review_release' status is
removed from the settlement state machine on both sides of the
wallet/exchange parity contract."""

from __future__ import annotations

import json

from wallet_app.bridge import bridge_db
from wallet_app.bridge import exchange_settlement_admin as admin
from wallet_app.bridge import exchange_settlement_driver as drv

BUYER = "0x" + "11" * 20
SELLER = "0x" + "22" * 20
TREASURY = "0x" + "33" * 20


def _blob(to: str, reason: str) -> str:
    return json.dumps(
        {
            "to": to,
            "amount": "1",
            "fee": "0",
            "nonce": 7,
            "payload": {"exs_ref": "exs_x", "reason": reason},
            "signature": "ab" * 65,
        }
    )


def _row(reason: str, to: str) -> dict:
    return {
        "id": "exs_test",
        "escrow_out_tx": _blob(to, reason),
        "buyer_address": BUYER,
        "seller_address": SELLER,
    }


def test_settle_fee_reason_resolves_settle_without_config():
    """The audit repro: a leg-2 blob (reason 'settle_fee', to treasury)
    refused requeue with 'blob missing/unreadable' whenever config was
    unusable — the treasury-recipient fallback needs cfg. The reason is
    authoritative and must resolve with cfg=None."""
    assert admin._sweep_lane(_row("settle_fee", TREASURY), None) == "settle"


def test_admin_reason_sets_are_driver_vocabulary():
    """The admin classifies exactly what the driver writes: settle-leg
    statuses + the leg-2 marker; refund-leg statuses. 'released',
    'refund_pending' and 'locked' were listed but never written."""
    settle_reasons, refund_reasons = admin._sweep_reasons()
    assert settle_reasons == drv._SWEEP_REASON_SETTLE
    assert refund_reasons == drv._SWEEP_REASON_REFUND
    assert settle_reasons == frozenset({"settling", "queued_fee_settle", "settle_fee"})
    assert refund_reasons == frozenset({"refunding", "queued_fee_refund"})
    for bogus in ("released", "refund_pending", "locked"):
        assert bogus not in settle_reasons and bogus not in refund_reasons


def test_never_written_reasons_fall_through_to_recipient():
    """A blob carrying a reason outside the write vocabulary is not
    trusted — the recipient fallback still routes it."""
    assert admin._sweep_lane(_row("released", BUYER), None) == "settle"
    assert admin._sweep_lane(_row("locked", SELLER), None) == "refund"
    # …and an unrecognized reason + unrecognized recipient stays unresolved.
    assert admin._sweep_lane(_row("released", TREASURY), None) is None


def test_every_driver_written_reason_resolves_its_lane():
    """Every reason the driver can put in payload.reason maps to a lane —
    no written blob can hit the 'missing/unreadable' refusal."""
    for reason in drv._SWEEP_REASON_SETTLE:
        assert admin._sweep_lane(_row(reason, TREASURY), None) == "settle"
    for reason in drv._SWEEP_REASON_REFUND:
        assert admin._sweep_lane(_row(reason, SELLER), None) == "refund"


def test_needs_review_release_removed_from_settlement_vocab():
    """'needs_review_release' is a withdraw-lane status that leaked into
    the settlement vocabulary — nothing on either side generates it. It
    must be gone from every settlement set while the parity contract
    between wallet and exchange stays intact."""
    for status_set in (
        bridge_db._EXCHANGE_SETTLEMENT_STATUSES,
        bridge_db._EXCHANGE_SETTLEMENT_OPEN_STATUSES,
        bridge_db._EXCHANGE_SETTLEMENT_RESERVE_STATUSES,
        # #3352 replaced the committed-status tuple with the hash-driven
        # proven-absent set — the committed-since vocabulary lives there now.
        bridge_db._EXCHANGE_ETH_PROVEN_ABSENT_STATUSES,
    ):
        assert "needs_review_release" not in status_set
    assert "needs_review_release" not in drv._TRADE_STATUS_HANDLERS
    assert "needs_review_release" not in drv._MIRROR_FORWARD
    for targets in drv._MIRROR_FORWARD.values():
        assert "needs_review_release" not in targets

    from apps.exchange.simple_exchange import db as exchange_db
    from apps.exchange.simple_exchange.handlers.exchange import _TRADE_STATE_FORWARD

    assert "needs_review_release" not in exchange_db._SETTLEMENT_STATES
    assert "needs_review_release" not in _TRADE_STATE_FORWARD
    assert "needs_review_release" not in _TRADE_STATE_FORWARD["releasing"]
    # The wallet mirror map stays drift-pinned to the endpoint's.
    assert drv._MIRROR_FORWARD == _TRADE_STATE_FORWARD
