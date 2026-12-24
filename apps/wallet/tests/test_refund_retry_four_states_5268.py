"""#5268 AUDIT-WALLET-REFUSED-REFUND-NO-RESEND-1 pins.

A refund the chain refused could not be re-sent from three of the four
resumable states: the row keeps its pre-refund status while the refund
waits (#5109), the monitor's finish pass leaves every rejected-dead
envelope to the operator — and ``refund-retry`` only drove 'failed' rows.
'pending', 'insufficient_reserve' and 'rejected' rows carrying a dead
refund envelope had no exit short of editing the database by hand.

These pins drive the real ``_cmd_refund_retry`` end-to-end against a fake
node: the recorded refund reads chain-rejected, the pool and sealed scans
prove absence, and the replacement envelope must be signed, persisted with
the row's own status as the CAS predicate, and broadcast. The may-still-
seal invariant (a pooled or unclassifiable recorded refund is never
replaced) and the first-refund boundary (the automatic proof-gated drives
own first refunds for the non-'failed' states) are pinned as controls.

The second half pins the resolve-review exit shape: a freshly broadcast
refund is in flight, not a failure — the command must report it exactly
the way refund-retry does (#5109 semantics), never exit 1.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

GENESIS = "0x" + "b" * 40
PRIVKEY = "0x" + "11" * 32
USER = "0x" + "c" * 40
WTX = "0x" + "aa" * 32
DEAD_REFUND = "0x" + "dd" * 32

RESUMABLE_NON_FAILED = ("pending", "insufficient_reserve", "rejected")


class _ChainClient:
    """Fake node: empty pool, empty sealed scan, a scriptable account nonce,
    and a broadcast endpoint that records every POSTed envelope."""

    posts: list = []
    account: dict = {"nonce": 5}
    broadcast_ok: bool = True

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None, **kwargs):
        path = httpx.URL(url).path
        request = httpx.Request("GET", url)
        if path == "/rpc/mempool":
            return httpx.Response(200, json={"transactions": []}, request=request)
        if path == "/rpc/transactions":
            return httpx.Response(200, json={"transactions": []}, request=request)
        if path.startswith("/rpc/account/"):
            return httpx.Response(200, json=type(self).account, request=request)
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)

    async def post(self, url, json=None, **kwargs):
        type(self).posts.append((url, json))
        request = httpx.Request("POST", url)
        if httpx.URL(url).path == "/rpc/transaction" and type(self).broadcast_ok:
            return httpx.Response(200, json={"transaction_hash": "0x" + "ee" * 32}, request=request)
        return httpx.Response(500, json={"detail": "boom"}, request=request)


class _NullLock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *args):
        return False


def _row(status: str, *, with_intent: bool = True) -> dict:
    row = {
        "id": "w1",
        "ait_tx_hash": WTX,
        "from_address": USER,
        "amount_ait": "1.5",
        "status": status,
    }
    if with_intent:
        row["refund_tx_hash"] = DEAD_REFUND
        row["refund_envelope"] = '{"dead": true}'
    return row


def _wire(monkeypatch, row: dict, *, chain_view):
    """Wire the wdm module + a db namespace onto one shared row dict.

    The intent write honors its CAS predicate exactly the way the real
    update does: a write whose expected_statuses does not contain the row's
    current status loses the race and returns False.
    """
    from wallet_app.bridge import bridge_monitor, bridge_withdraw_monitor as wdm

    monkeypatch.setenv("CHAIN_ID", "test-chain")
    monkeypatch.setattr(httpx, "AsyncClient", _ChainClient)
    # #5030 guard: the shared-payout probe reads a live sqlite state table
    # the test has no business creating — the import inside
    # _submit_bridge_refund is runtime, so patching the monitor attribute
    # proves the accounts differ exactly the way a split-account deploy does.
    monkeypatch.setattr(bridge_monitor, "_shared_payout_account", lambda addr: False)
    monkeypatch.setattr(wdm, "BLOCKCHAIN_RPC_URL", "http://test-rpc")
    monkeypatch.setattr(wdm, "GENESIS_WALLET_ADDRESS", GENESIS)
    monkeypatch.setattr(wdm, "GENESIS_WALLET_PRIVATE_KEY", PRIVKEY)
    monkeypatch.setattr(wdm, "_REFUND_MEMPOOL_LIMIT", 100)
    monkeypatch.setattr(wdm, "_eth_release_file_lock", lambda: _NullLock())

    async def _fetch(hash):
        return chain_view

    monkeypatch.setattr(wdm, "_fetch_withdraw_tx", _fetch)

    intent_writes: list[dict] = []

    def _record_intent(tx_hash, refund_hash, envelope, expected_statuses=None):
        intent_writes.append({"refund_hash": refund_hash, "expected_statuses": set(expected_statuses or ())})
        if expected_statuses is not None and row["status"] not in expected_statuses:
            return False
        row["refund_tx_hash"] = refund_hash
        row["refund_envelope"] = envelope
        return True

    def _record_status(tx_hash, status, **kwargs):
        expected = kwargs.get("expected_statuses")
        if expected is not None and row["status"] not in expected:
            return False
        row["status"] = status
        return True

    monkeypatch.setattr(wdm, "set_withdrawal_refund_intent", _record_intent)
    monkeypatch.setattr(wdm, "update_withdrawal_status", _record_status)
    monkeypatch.setattr(wdm, "get_withdrawal_by_ait_tx_hash", lambda h: dict(row))

    db = SimpleNamespace(
        get_withdrawal_by_ait_tx_hash=lambda h: dict(row),
        get_other_refund_tx_hashes=lambda h: set(),
        get_unresolved_withdrawals=lambda: [],
        update_withdrawal_status=_record_status,
    )
    return wdm, db, intent_writes


def _args(**over):
    base = {
        "ait_tx_hash": WTX,
        "confirm": True,
        "note": "operator re-drive",
        "operator": "tester",
    }
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _reset():
    _ChainClient.posts = []
    _ChainClient.account = {"nonce": 5}
    _ChainClient.broadcast_ok = True
    yield


def _rejected_view():
    return {"status": "rejected", "block_height": None, "tx_hash": DEAD_REFUND, "rejection_reason": "nonce consumed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", RESUMABLE_NON_FAILED)
async def test_rejected_dead_envelope_replaced_from_every_resumable_state(monkeypatch, state):
    """DEFECT p1-p3 — the audit's exact scenario: the first refund was
    refused on chain (its nonce was consumed by another payment), the row
    sits in one of the three non-'failed' resumable states carrying the
    dead intent. refund-retry must sign, persist and broadcast a
    replacement — pre-fix it refused at the gate: "only drives 'failed'
    rows". The intent-write CAS predicate must be the row's own status."""
    from wallet_app.bridge import withdraw_admin

    row = _row(state)
    wdm, db, intent_writes = _wire(monkeypatch, row, chain_view=_rejected_view())

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 0
    broadcasts = [p for p in _ChainClient.posts if httpx.URL(p[0]).path == "/rpc/transaction"]
    assert broadcasts, "no replacement refund was broadcast"
    envelope = broadcasts[-1][1]
    assert envelope["to"].lower() == USER.lower()
    assert envelope["payload"]["withdrawal"] == WTX
    # the recorded dead intent is overwritten by the fresh envelope's hash,
    # and the CAS predicate is the status this pass actually read
    assert row["refund_tx_hash"] != DEAD_REFUND
    assert intent_writes and intent_writes[-1]["expected_statuses"] == {state}


@pytest.mark.asyncio
async def test_failed_state_still_replaced(monkeypatch):
    """CONTROL p4 — the 'failed' path the command always drove keeps working
    exactly as before: rejected-dead intent, fresh replacement broadcast."""
    from wallet_app.bridge import withdraw_admin

    row = _row("failed")
    wdm, db, intent_writes = _wire(monkeypatch, row, chain_view=_rejected_view())

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 0
    assert [p for p in _ChainClient.posts if httpx.URL(p[0]).path == "/rpc/transaction"]
    assert intent_writes and intent_writes[-1]["expected_statuses"] == {"failed"}


@pytest.mark.asyncio
async def test_resolve_review_reports_in_flight_refund_as_success(monkeypatch):
    """DEFECT p5 — after resolve-review sends a refund that is merely in
    flight, the row keeps 'failed' + the refund intent (#5109). Pre-fix the
    command printed the status and exited 1 although everything was exactly
    right; refund-retry exits 0 in the same shape. The exit code and the
    in-flight message must match the refund-retry contract."""
    from wallet_app.bridge import withdraw_admin

    row = {"id": "w1", "ait_tx_hash": WTX, "from_address": USER, "amount_ait": "1.5", "status": "needs_review"}
    wdm, db, intent_writes = _wire(monkeypatch, row, chain_view=None)
    args = _args()

    rc = await withdraw_admin._apply_review_resolution(wdm, db, args, dict(row), False)

    assert rc == 0
    assert row["status"] == "failed"
    assert row.get("refund_tx_hash"), "the in-flight refund intent must be on the row"


@pytest.mark.asyncio
async def test_refunded_row_still_refused(monkeypatch):
    """CONTROL p6 — the double-pay guard is untouched: an already refunded
    row is never driven, no matter what the chain shows."""
    from wallet_app.bridge import withdraw_admin

    row = _row("refunded")
    wdm, db, _ = _wire(monkeypatch, row, chain_view=_rejected_view())

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 1
    assert _ChainClient.posts == []


@pytest.mark.asyncio
async def test_non_resumable_state_refused(monkeypatch):
    """CONTROL p7 — operator-owned and terminal states stay refused:
    'needs_review' is not in the resumable set, no envelope is signed."""
    from wallet_app.bridge import withdraw_admin

    row = _row("needs_review")
    wdm, db, _ = _wire(monkeypatch, row, chain_view=_rejected_view())

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 1
    assert _ChainClient.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", RESUMABLE_NON_FAILED)
async def test_intentless_non_failed_row_refused(monkeypatch, state):
    """CONTROL p8 — the first-refund boundary: a row in a non-'failed'
    resumable state carrying NO refund intent is refused — the first
    refund for those states belongs to the automatic proof-gated drives
    (the rejected drive's canonical-burn finality gate above all)."""
    from wallet_app.bridge import withdraw_admin

    row = _row(state, with_intent=False)
    wdm, db, _ = _wire(monkeypatch, row, chain_view=None)

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 1
    assert _ChainClient.posts == []


@pytest.mark.asyncio
async def test_failed_state_intentless_still_signs(monkeypatch):
    """CONTROL p9 — the command's original purpose is unchanged: a 'failed'
    row with no recorded intent gets its first refund here, because the
    'failed' transition itself is the terminal-release proof (#5067)."""
    from wallet_app.bridge import withdraw_admin

    row = _row("failed", with_intent=False)
    wdm, db, _ = _wire(monkeypatch, row, chain_view=None)

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert rc == 0
    assert [p for p in _ChainClient.posts if httpx.URL(p[0]).path == "/rpc/transaction"]


@pytest.mark.asyncio
async def test_still_pending_envelope_never_replaced(monkeypatch):
    """CONTROL p10 — the may-still-seal invariant: a recorded refund the
    chain still shows pending must never be replaced. The probe raises
    inside the lane, the lane's ops-error containment swallows it into the
    retry-shaped outcome, and nothing is signed or broadcast — the intent
    on the row is byte-identical afterwards. The exit is the honest
    in-flight shape (the refund genuinely is still pooled). (The probe is
    status-agnostic; the widened states pass through the same code, as
    p1-p3 prove by reaching the lane at all.)"""
    from wallet_app.bridge import withdraw_admin

    row = _row("failed")
    wdm, db, _ = _wire(monkeypatch, row, chain_view={"state": "pending", "tx_hash": DEAD_REFUND})

    rc = await withdraw_admin._cmd_refund_retry(wdm, db, _args())

    assert [p for p in _ChainClient.posts if httpx.URL(p[0]).path == "/rpc/transaction"] == []
    assert row["refund_tx_hash"] == DEAD_REFUND
    assert row["refund_envelope"] == '{"dead": true}'
    assert rc == 0
