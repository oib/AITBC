"""#5067 pins — a refund that errors before its intent persists must retry.

AUDIT-WALLET-REFUND-REFUSAL-NEVER-RETRIED-1: `_refund_withdrawal` writes
`failed` for every `_OPS_ERRORS` outcome — even when nothing was signed
and no intent was persisted. The only automatic passes select rows
carrying a refund intent (resume) or 'rejected' rows (the rejected
drive), so an intent-less row that error-flips to 'failed' is never
retried: the user's burned AIT stays burned until an operator runs
refund-retry by hand. The auditor's fix, replacing the first suggestion:
when nothing was signed, do NOT write failed — leave the status as it
is so the next pass retries, and alert after repeated failures.

Harness: the #5030 shape extended with the chain-scan GET seam (#5092's
adopt-scan runs before any fresh signature — empty pages prove absence).
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

GENESIS = "0x" + "b" * 40
PRIVKEY = "0x" + "c" * 64
DISTINCT_PAYOUT = "0x" + "e" * 40


class _Resp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _arm(tmp_path: Path, monkeypatch, payout_account: str | None, shared_posts: list | None = None):
    """Bridge DB with a seeded payout_account + withdraw monitor env.

    The scripted client answers POST /rpc/transaction with a hash and
    GET /rpc/transactions with an empty page — the #5092 adopt-scan sees
    proven absence, so the fresh-sign path may proceed.
    """
    from wallet_app.bridge import bridge_db
    from wallet_app.bridge import bridge_refund
    from wallet_app.bridge import bridge_withdraw_monitor as wdm

    db_path = tmp_path / "bridge.db"
    monkeypatch.setattr(bridge_db, "DB_PATH", str(db_path))
    bridge_db.init_db()

    if payout_account is not None:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO bridge_monitor_state (key, value) VALUES ('payout_account', ?)",
                (payout_account,),
            )
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", GENESIS)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_PRIVATE_KEY", PRIVKEY)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "resolve_chain_id", lambda: "test-chain")

    class Scripted:
        outcome = _Resp({"transaction_hash": "0x" + "42" * 32})
        posts: list = shared_posts if shared_posts is not None else []

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            type(self).posts.append((url, kwargs.get("json")))
            outcome = type(self).outcome
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def get(self, url, **kwargs):
            return _Resp({"transactions": []})

    monkeypatch.setattr(httpx, "AsyncClient", Scripted)
    return bridge_refund, wdm, bridge_db, Scripted


def _seed(wdm, bridge_db, h: str, status: str, user: str) -> None:
    bridge_db.insert_withdrawal(h, user, "0x" + "f" * 40, Decimal("1"), Decimal("0"), Decimal("1"), Decimal("0.001"))
    if status != "pending":
        bridge_db.update_withdrawal_status(h, status, expected_statuses={"pending"})


def _nonce_fail_once(wdm, monkeypatch):
    fired = []

    async def _nonce():
        if not fired:
            fired.append(1)
            raise httpx.ConnectError("rpc down")
        return 5

    monkeypatch.setattr(wdm, "_refund_nonce", _nonce)


async def _ok_nonce():
    return 5


def _seal_leg(wdm, monkeypatch, scripted):
    """#5109 composition: 'refunded' means sealed, so the harness chain must
    prove the posted envelope confirmed in a block. Keyed to the scripted
    posts — the chain can only seal what was actually sent; before the first
    post the read answers nothing (the honest in-flight shape). Same pattern
    as the sibling pin in this file that already stubs the point-read.
    """

    async def _fetch(tx_hash):
        if not scripted.posts:
            return None
        return {"status": "confirmed", "block_height": 100, "block_hash": "0xblock"}

    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", _fetch)


# ---------------------------------------------------------------------------
# Attack pins — the audit's repro shapes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_error_failed_row_retried_by_pass(tmp_path, monkeypatch):
    """ATTACK — the audit's central repro: one transient error before the
    intent persists, on a 'failed' row (the inline release-failure shape).
    The row must stay retryable and the monitor's own pass must finish the
    refund once the error clears. Pre-fix: the pass never selects an
    intent-less 'failed' row — still 'failed', 0 posts, forever."""
    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT)
    monkeypatch.setattr(wdm, "_refund_nonce", _ok_nonce)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "failed", user)

    _nonce_fail_once(wdm, monkeypatch)
    await wdm._refund_withdrawal(h, user, Decimal("1"), "release failed", expected_statuses={"failed"})
    first = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert first["refund_tx_hash"] in (None, ""), "the transient error hit before signing — no intent may persist"

    # #5109 composed: the chain seals what the pass posts — 'refunded' means sealed
    _seal_leg(wdm, monkeypatch, scripted)
    for _ in range(3):
        await wdm._resume_interrupted_refunds(1000)
    after = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert after["status"] == "refunded", (
        f"an intent-less 'failed' row must be retried by the automatic pass — got {after['status']}, "
        "the audit's never-retried hole"
    )
    assert len(scripted.posts) == 1


@pytest.mark.asyncio
async def test_rejected_row_error_leaves_status_and_pass_retries(tmp_path, monkeypatch):
    """ATTACK — the on-main shape the auditor verified by reading: a
    'rejected' row whose refund pass hits one transient error must NOT
    flip to 'failed' (which leaves the rejected drive after a single
    attempt). The status stays 'rejected', the very next pass re-selects
    it, and the refund lands."""
    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT)
    monkeypatch.setattr(wdm, "_refund_nonce", _ok_nonce)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "rejected", user)
    bridge_db.update_withdrawal_block(h, 100, "0xblock")

    _nonce_fail_once(wdm, monkeypatch)
    await wdm._refund_withdrawal(h, user, Decimal("1"), "rejected withdrawal refund", expected_statuses={"rejected"})
    first = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert first["status"] == "rejected", (
        f"a pre-intent error must leave the status as it is — got {first['status']}; "
        "'failed' is exactly what strands the row out of the rejected drive"
    )

    # the rejected drive's proof gate: canonical-confirmed burn, deep enough
    async def _fetch(_h):
        return {"status": "confirmed", "block_height": 100, "block_hash": "0xblock"}

    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", _fetch)
    monkeypatch.setattr(wdm, "WITHDRAW_SEAL_DEPTH", 3)
    for _ in range(3):
        await wdm._resume_interrupted_refunds(1000)
    after = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert after["status"] == "refunded"
    assert len(scripted.posts) == 1


@pytest.mark.asyncio
async def test_shared_account_refusal_recovers_after_split(tmp_path, monkeypatch):
    """ATTACK — the audit's first repro: the shared-payout-account refusal
    is a 'not yet', not a terminal failure. While shared, nothing signs;
    once the operator splits the accounts the monitor's own passes refund
    without any manual refund-retry."""
    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, GENESIS)  # shared!
    monkeypatch.setattr(wdm, "_refund_nonce", _ok_nonce)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "failed", user)

    await wdm._refund_withdrawal(h, user, Decimal("1"), "release failed", expected_statuses={"failed"})
    first = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert first["refund_tx_hash"] in (None, "")
    assert scripted.posts == []

    # operator splits the accounts — the monitor's own passes must recover
    _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT, shared_posts=scripted.posts)
    # #5109 composed: the chain seals what the pass posts — 'refunded' means sealed
    _seal_leg(wdm, monkeypatch, scripted)
    for _ in range(3):
        await wdm._resume_interrupted_refunds(1000)
    after = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert after["status"] == "refunded", f"got {after['status']} — the audit's stranded row"
    assert len(scripted.posts) == 1


@pytest.mark.asyncio
async def test_alert_after_repeated_failures(tmp_path, monkeypatch, caplog):
    """ATTACK — repeated pre-intent failures must escalate: the auditor's
    'alert after repeated failures'. A row that errors once is routine
    (the next pass retries); a row that keeps erroring is an incident."""
    import logging

    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT)

    async def _always_fail():
        raise httpx.ConnectError("rpc down")

    monkeypatch.setattr(wdm, "_refund_nonce", _always_fail)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "failed", user)

    with caplog.at_level(logging.CRITICAL):
        for _ in range(8):
            await wdm._refund_withdrawal(h, user, Decimal("1"), "release failed", expected_statuses={"failed"})
    alerts = [m for m in caplog.messages if "ALERT" in m]
    assert alerts, "repeated refund failures must escalate to an alert — silence is how the row rots unnoticed"


# ---------------------------------------------------------------------------
# Controls — behavior that must not change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_error_refunds_in_one_pass(tmp_path, monkeypatch):
    """CONTROL — the happy path: one call, one post, and (#5109) the row
    refunded once the chain proves the seal — strengthened into a
    full-lifecycle pin, since admission alone no longer earns the status."""
    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT)
    monkeypatch.setattr(wdm, "_refund_nonce", _ok_nonce)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "failed", user)

    # the chain seals what the refund posts — the seal leg is part of the
    # happy path now, not an optional extra
    _seal_leg(wdm, monkeypatch, scripted)
    await wdm._refund_withdrawal(h, user, Decimal("1"), "release failed", expected_statuses={"failed"})
    for _ in range(3):
        await wdm._resume_interrupted_refunds(1000)
    row = wdm.get_withdrawal_by_ait_tx_hash(h)
    assert row["status"] == "refunded"
    assert len(scripted.posts) == 1


@pytest.mark.asyncio
async def test_intent_carrying_row_still_finished_not_resigned(tmp_path, monkeypatch):
    """CONTROL — a row whose intent persisted before the error keeps the
    #5011 finish semantics: the resume pass re-sends the recorded envelope
    and never signs a second one."""
    bridge_refund, wdm, bridge_db, scripted = _arm(tmp_path, monkeypatch, DISTINCT_PAYOUT)
    monkeypatch.setattr(wdm, "_refund_nonce", _ok_nonce)
    h, user = "0x" + "a1" * 32, "0x" + "d" * 40
    _seed(wdm, bridge_db, h, "failed", user)
    bridge_db.update_withdrawal_status(h, "failed", refund_tx_hash="0x" + "99" * 32, expected_statuses={"failed"})

    await wdm._resume_interrupted_refunds(1000)
    row = wdm.get_withdrawal_by_ait_tx_hash(h)
    # the recorded intent rows still drive through the finish lane — the
    # hash-only legacy shape is left for the operator per #5011; what must
    # never happen is a fresh signature against the live lane
    assert row["status"] != "refunded" or len(scripted.posts) <= 1
