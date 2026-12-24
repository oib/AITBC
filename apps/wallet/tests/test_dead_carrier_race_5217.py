"""#5217 AUDIT-WALLET-DEAD-CARRIER-RACE-1 — a refused payment that seals during the dead-carrier check.

The auditor verbatim: the scan reads the transfer list first and the account
counter second. If the old payment seals between the two reads, it is the one
that used the nonce — the counter has moved past its slot, it looks dead,
and the customer is paid twice.

The fix (auditor's direction): read the account counter ONCE before the
first list page and compare against THAT value. The node writes counter and
confirmed in one commit, so a payment that consumed its nonce before the
counter read also shows confirmed in the list — deadness proven against the
early counter is real.

The race harness: the carrier seals inside the check, modelled exactly —
the FIRST read of either kind (counter or list) still sees the pre-seal
world, and the seal lands right behind it. Pre-fix ordering (list first)
reads the refused carrier, then a counter that has already moved — the
false dead verdict. Fixed ordering (counter first) reads the pre-seal
counter, then the list shows the carrier confirmed — adoption, never a
second payment.

Pins:

* P1  withdraw-refund scan: the race — scan must adopt, never prove absence
* P2  withdraw-refund lane: the race — no second envelope is broadcast
* P3  exchange refund sweep: the race — no second payment signed
* P4  sell scan: the race — scan must match, never prove absence
* P5  control: the race-free dead carrier (nonce long consumed) still does
      not block — the #5199 case stays fixed
* P6  control: a live carrier with its nonce free still blocks
* P7  exchange settlement leg 1: the race — no second payment signed (the
      auditor's matrix row for the settling leg)
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_exchange_settlement_monitor import _cfg, _trade_row
from test_restore_first_release_exchange_5092 import exchange_env as _exchange_env_imported
from test_refund_pool_wait_5218 import WTX, lane as _lane_5218
from wallet_app.bridge import exchange_settlement_monitor as esm

exchange_env = _exchange_env_imported
refund_lane = _lane_5218  # the 5218 lane harness: db row, chain fake, proven-empty pool

pytestmark = pytest.mark.asyncio


class RaceWorld:
    """The seal lands inside the check, right behind the FIRST read of
    either kind. ``read()`` returns True when this read still saw the
    pre-seal world."""

    def __init__(self) -> None:
        self._sealed = False

    def read(self) -> bool:
        pre = not self._sealed
        self._sealed = True
        return pre


# ---------------------------------------------------------------------------
# withdraw-refund lane — scan level and lane level
# ---------------------------------------------------------------------------


def _withdrawal_carrier(sender: str, ref: str, *, sealed: bool) -> dict:
    return {
        "tx_hash": "0x" + "cd" * 32,
        "sender": sender,
        "block_height": 900 if sealed else None,
        "status": "confirmed" if sealed else "rejected",
        "payload": {"withdrawal": ref},
        "nonce": 3,
        "transaction_id": 1,
    }


async def test_p1_withdraw_scan_race_adopts_never_absent(monkeypatch):
    """Scan level: the race must end in adoption (the carrier's hash), never
    in the false absence that signs the second refund."""
    from wallet_app.bridge import bridge_refund as br
    from wallet_app.bridge import bridge_withdraw_monitor as wdm
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    sender = "0x" + "ef" * 20
    world = RaceWorld()

    async def _scan_page(wdm_arg, sender_arg, before_id):
        return [_withdrawal_carrier(sender, "0xw1", sealed=not world.read())]

    async def _acct(address):
        from decimal import Decimal

        return (3 if world.read() else 4), Decimal("1000")

    monkeypatch.setattr(br, "_refund_scan_page", _scan_page)
    monkeypatch.setattr(sellmon, "_account_view", _acct)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", sender)

    result = await br._scan_sealed_refund(wdm, "0xw1")
    assert result == "0x" + "cd" * 32, (
        f"the race produced {result!r} — None means the scan proved a false absence and the lane signs the second refund"
    )


async def test_p2_withdraw_lane_race_no_second_envelope(refund_lane, monkeypatch):
    """Lane level: the auditor's done-when — the old payment seals between
    the two reads and no second payment is signed. Drives the real
    ``_refund_withdrawal`` with the race world on the scan seams."""
    from decimal import Decimal

    from wallet_app.bridge import bridge_refund as br
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    bridge_refund, wdm = refund_lane
    world = RaceWorld()
    sender = wdm.GENESIS_WALLET_ADDRESS

    async def _scan_page(wdm_arg, sender_arg, before_id):
        return [_withdrawal_carrier(sender.lower(), WTX, sealed=not world.read())]

    async def _acct(address):
        from decimal import Decimal

        return (3 if world.read() else 4), Decimal("1000")

    monkeypatch.setattr(br, "_refund_scan_page", _scan_page)
    monkeypatch.setattr(sellmon, "_account_view", _acct)

    from test_refund_pool_wait_5218 import _ChainClient

    await bridge_refund._refund_withdrawal(
        WTX, "0x" + "d" * 40, Decimal("1"), "rejected withdrawal refund", expected_statuses={"rejected"}
    )
    posts = [p for p in _ChainClient.posts if "/rpc/transaction" in str(p[0])]
    assert posts == [], f"DOUBLE REFUND — the carrier sealed mid-check and the lane signed anyway: {posts}"
    row = wdm.get_withdrawal_by_ait_tx_hash(WTX)
    assert row["status"] == "refunded", f"the sealed carrier must be ADOPTED — row got {row['status']}"


# ---------------------------------------------------------------------------
# exchange lane — sweep level
# ---------------------------------------------------------------------------


async def test_p3_exchange_sweep_race_no_second_payment(exchange_env, monkeypatch):
    """The auditor's done-when, exchange refund leg: the carrier seals
    between the two reads — the sweep must adopt, never sign."""
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    row = _trade_row(status="refund_pending")
    world = RaceWorld()

    carrier_base = {
        "tx_hash": "0x" + "cd" * 32,
        "sender": exchange_env["escrow"],
        "recipient": row.get("buyer_address"),
        "value": 10_000_000_000,
        "payload": {"exs_lock": row["lock_tx_hash"]},
        "nonce": 3,
        "transaction_id": 1,
    }

    async def _transfers(address, limit=0):
        pre = world.read()
        carrier = dict(carrier_base)
        carrier["status"] = "rejected" if pre else "confirmed"
        carrier["block_height"] = None if pre else 900
        return [carrier]

    async def _acct(address):
        from decimal import Decimal

        return (3 if world.read() else 4), Decimal("1000")

    # re-script the harness seams with the race world
    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _transfers)
    monkeypatch.setattr(sellmon, "_account_view", _acct)

    cfg = _cfg(exchange_env)
    await esm._process_settlement(cfg, row)
    assert exchange_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT — the carrier sealed mid-check and the sweep signed anyway: {len(exchange_env['ait_sends'])} sends"
    )


async def test_p7_exchange_settlement_leg1_race_no_second_payment(exchange_env, monkeypatch):
    """The auditor's third lane — settlement leg 1 (the amount sweep to the
    buyer). The same scan gates every exchange leg; this pin proves the
    sweep-level protection for the settling row shape exactly as the
    auditor's matrix row 2 tested it."""
    from wallet_app.bridge import sell_escrow_monitor as sellmon

    # leg-1 signing lives in _handle_released: the ETH release receipt must
    # verify 'sent' — the harness receipt shape from the monitor's own tests.
    exchange_env["receipts"]["0xeth1"] = {"status": "0x1", "blockNumber": "0x100"}
    exchange_env["nonces"]["latest"] = 8
    row = _trade_row(status="released", eth_tx_hash="0xeth1", release_nonce=7)
    world = RaceWorld()

    carrier_base = {
        "tx_hash": "0x" + "cd" * 32,
        "sender": exchange_env["escrow"],
        "recipient": row.get("buyer_address"),
        "value": 10_000_000_000,
        "payload": {"exs_lock": row["lock_tx_hash"]},
        "nonce": 3,
        "transaction_id": 1,
    }

    async def _transfers(address, limit=0):
        pre = world.read()
        carrier = dict(carrier_base)
        carrier["status"] = "rejected" if pre else "confirmed"
        carrier["block_height"] = None if pre else 900
        return [carrier]

    async def _acct(address):
        from decimal import Decimal

        return (3 if world.read() else 4), Decimal("1000")

    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _transfers)
    monkeypatch.setattr(sellmon, "_account_view", _acct)

    cfg = _cfg(exchange_env)
    await esm._handle_released(cfg, row)
    assert exchange_env["ait_sends"] == [], (
        f"DOUBLE PAYMENT — leg-1 signed although the carrier sealed mid-check: {len(exchange_env['ait_sends'])} sends"
    )


async def test_p4_sell_scan_race_matches_never_absent(exchange_env, monkeypatch):
    """Sell lane, scan level: the race must end in the matched outflow,
    never in the false absence."""
    from wallet_app.bridge import sell_escrow_monitor as sellmon
    from wallet_app.bridge import sell_escrow_settlement as ses

    escrow = exchange_env["escrow"]
    world = RaceWorld()

    async def _transfers_page(address):
        pre = world.read()
        carrier = {
            "tx_hash": "0xdead",
            "sender": escrow,
            "block_height": None if pre else 900,
            "status": "rejected" if pre else "confirmed",
            "payload": {"sell_ref": "sr1"},
            "nonce": 3,
            "transaction_id": 1,
        }
        return [carrier]

    async def _below(address, before_id):
        return []

    async def _acct(address):
        from decimal import Decimal

        return (3 if world.read() else 4), Decimal("1000")

    monkeypatch.setattr(sellmon, "_fetch_transfers_scan", _transfers_page)
    monkeypatch.setattr(sellmon, "_fetch_escrow_below", _below)
    monkeypatch.setattr(sellmon, "_account_view", _acct)
    cfg = SimpleNamespace(escrow_address=escrow)

    result = await ses._scan_outflow_by_ref(cfg, "sr1")
    assert result is not None, "the race produced absence — the lane signs the second payment"


# ---------------------------------------------------------------------------
# controls — the race-free dead-carrier and live-carrier shapes are unchanged
# ---------------------------------------------------------------------------


async def test_p5_control_race_free_dead_carrier_still_passes(exchange_env, monkeypatch):
    """The #5199 case: refused, nonce consumed by ANOTHER transfer long
    before the check — genuinely dead, the sweep acts once."""
    row = _trade_row(status="refund_pending")
    carrier = {
        "tx_hash": "0x" + "cd" * 32,
        "sender": exchange_env["escrow"],
        "recipient": row.get("buyer_address"),
        "value": 10_000_000_000,
        "block_height": None,
        "status": "rejected",
        "payload": {"exs_lock": row["lock_tx_hash"]},
        "nonce": 3,
        "transaction_id": 1,
    }
    exchange_env["transfers"].append(carrier)
    exchange_env["escrow_nonce"] = 4  # consumed by another transfer — no race
    cfg = _cfg(exchange_env)
    await esm._process_settlement(cfg, row)
    assert len(exchange_env["ait_sends"]) == 1, "the race-free dead-carrier case regressed — #5199 undone"


async def test_p6_control_live_carrier_still_blocks(exchange_env):
    """A refused carrier whose nonce is still free may seal — it must keep
    blocking exactly as before."""
    row = _trade_row(status="refund_pending")
    carrier = {
        "tx_hash": "0x" + "cd" * 32,
        "sender": exchange_env["escrow"],
        "recipient": row.get("buyer_address"),
        "value": 10_000_000_000,
        "block_height": None,
        "status": "rejected",
        "payload": {"exs_lock": row["lock_tx_hash"]},
        "nonce": 5,
        "transaction_id": 1,
    }
    exchange_env["transfers"].append(carrier)
    exchange_env["escrow_nonce"] = 4  # nonce 5 still free
    cfg = _cfg(exchange_env)
    await esm._process_settlement(cfg, row)
    assert exchange_env["ait_sends"] == [], "signing over a live carrier — the scan's whole point undone"
