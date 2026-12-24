"""Pins for AUDIT-WALLET-WITHDRAW-OVER-CAP-DOUBLE-REFUND-1 (#5011).

The refund lane persists only the envelope HASH before broadcast (#3330)
— never the signed bytes. A stop after the node accepted the refund POST
but before the row flipped to 'refunded' leaves the row in its pre-refund
status with nothing the resume can finish: the next drain signs a BRAND
NEW envelope at the next nonce and broadcasts it — the AIT refund pays
twice (auditor repro: nonces 0 and 1, row 'refunded' carrying only the
second hash).

The fix persists the full signed envelope beside the hash. Any repeat
refund invocation for a row that carries one finishes THAT envelope —
probe-adopt when the chain already sealed it, re-send the identical
bytes otherwise — and never signs a second one:

- P1: kill after POST acceptance; the restart drain re-sends byte-identical
  bytes (same nonce, same signature) — one payment, never two.
- P2: the envelope sealed during the stop — the restart adopts it without
  any new POST.
- P3: a timeout parks 'failed' with the envelope recorded; the resume
  pass finishes the same envelope later (the auditor's 150112 follow-up).
  A 'failed' row that never carried refund intent is never re-driven.
- P4: a legacy hash-only row (pre-fix production shape) is never
  re-signed blind — adopt when sealed, left for the operator otherwise.
- control: an uninterrupted over-cap refund posts exactly once.
"""

from __future__ import annotations

import json

import httpx
import pytest

from wallet_app.bridge import bridge_db
from wallet_app.bridge.bridge_db_withdrawals import get_withdrawal_by_ait_tx_hash as get
from apps.wallet.tests.test_bridge_withdraw_monitor import monitor_env as _imported_monitor_env

# pytest registers a fixture under its module-attribute name: rebind the
# imported fixture so it collects under its own name here (a plain
# ``import monitor_env`` collides with every test parameter for ruff F811).
monitor_env = _imported_monitor_env
from apps.wallet.tests.test_withdraw_over_cap_4234 import HASH, OVER_CAP_ETH, _no_exchange_db, _withdrawal


class _R:
    def __init__(s, d, code=200):
        s.d = d
        s.status_code = code

    def raise_for_status(s):
        if s.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)

    def json(s):
        return s.d


def _node_get(node, url):
    if "/rpc/account/" in url:
        return _R({"nonce": len(node.sealed), "balance": 10**15})
    if "/rpc/mempool" in url:
        txs = [dict(tx, **{"from": tx["from"], "sender": tx["from"]}) for tx in node.mempool.values()]
        return _R({"transactions": txs, "success": True, "count": len(txs), "nonce_view_complete": True})
    if "/rpc/transaction/" in url:
        h = url.rsplit("/", 1)[-1]
        if h in node.sealed:
            return _R({"tx_hash": h, "status": "confirmed", "block_height": 100, "block_hash": "0xabc"})
        if h in node.mempool:
            return _R({"tx_hash": h, "status": "pending", "state": "pending"})
        return _R({"detail": "not found"}, code=404)
    return _R({"transactions": [], "success": True, "count": 0})


def _node_post(node, tx):
    if node.kill:
        node.kill = False
        node.mempool[_h(tx)] = dict(tx)
        raise Kill()
    if node.timeout:
        node.timeout = False
        node.mempool[_h(tx)] = dict(tx)
        raise httpx.ReadTimeout("t")
    tx_hash = _h(tx)
    node.mempool[tx_hash] = dict(tx)
    return _R({"transaction_hash": tx_hash})


class Kill(BaseException):
    pass


class Node:
    """Stub chain node: mempool/sealed split, nonce = sealed count.

    POSTed envelopes enter the mempool; the test seals them explicitly.
    `/rpc/transaction/<hash>` answers pending for mempool entries,
    confirmed+block_height for sealed ones, 404 otherwise.
    """

    def __init__(self):
        self.mempool: dict[str, dict] = {}
        self.sealed: dict[str, dict] = {}
        self.kill = False
        self.timeout = False

    def client(self):
        node = self

        class C:
            def __init__(s, *a, **k):
                pass

            async def __aenter__(s):
                return s

            async def __aexit__(s, *a):
                return False

            async def get(s, url, **k):
                return _node_get(node, url)

            async def post(s, url, json=None, **k):
                return _node_post(node, json)

        return C

    def seal_all(self):
        for h, _tx in list(self.mempool.items()):
            self.sealed[h] = self.mempool.pop(h)


def _h(tx: dict) -> str:
    """The lane's own deterministic hash for a signed envelope."""
    import hashlib

    canonical = json.dumps(tx, sort_keys=True, separators=(",", ":")).encode()
    return f"0x{hashlib.sha256(canonical).hexdigest()}"


@pytest.fixture
def node(monitor_env, monkeypatch, tmp_path):
    _no_exchange_db(tmp_path, monkeypatch)
    monkeypatch.setenv("CHAIN_ID", "test-chain")
    n = Node()
    monkeypatch.setattr("wallet_app.bridge.bridge_refund.httpx.AsyncClient", n.client())
    return n


def _over_cap(status: str = "pending") -> None:
    _withdrawal(OVER_CAP_ETH, status=status)


@pytest.mark.asyncio
@pytest.mark.parametrize("st", ["pending", "insufficient_reserve"])
async def test_p1_stop_after_post_resends_same_envelope(monitor_env, node, st):
    """Headline: kill after the node accepted the refund POST — the restart
    drain must finish the SAME envelope, never sign a second one."""
    _over_cap(status=st)
    node.kill = True
    with pytest.raises(Kill):
        await monitor_env._drain_pending_releases()

    mid = get(HASH)
    first_posts = [dict(tx) for tx in node.mempool.values()]
    assert len(first_posts) == 1  # exactly one refund was broadcast before the stop
    assert mid["refund_tx_hash"]  # the intent landed before the POST (#3330)

    # production restart leg: the resume pass runs before the drains
    out = await monitor_env._resume_interrupted_refunds(1000)
    await monitor_env._drain_pending_releases()
    row = get(HASH)
    all_posts = list(node.mempool.values())
    nonces = {p["nonce"] for p in all_posts}
    sigs = {p["signature"] for p in all_posts}
    print(out, row["status"], len(all_posts), nonces)
    # #5109: the re-sent envelope is merely pooled — 'refunded' means sealed,
    # so the row is still in flight here; the seal below completes it.
    assert row["status"] != "refunded"
    # Every broadcast for this row is the identical envelope — one payment,
    # never two. Pre-fix the restart signs a fresh nonce: {0, 1}.
    assert len(nonces) == 1
    assert len(sigs) == 1
    # the row carries the FIRST envelope's hash, not a replacement's
    assert row["refund_tx_hash"] == _h(first_posts[0])
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    assert get(HASH)["status"] == "refunded"


@pytest.mark.asyncio
async def test_p2_sealed_during_stop_is_adopted_without_repost(monitor_env, node):
    """The envelope sealed while the process was down: the restart adopts
    the recorded hash — no second POST at all."""
    _over_cap(status="pending")
    node.kill = True
    with pytest.raises(Kill):
        await monitor_env._drain_pending_releases()
    node.seal_all()
    posts_before = len(node.sealed)

    await monitor_env._resume_interrupted_refunds(1000)
    await monitor_env._drain_pending_releases()
    row = get(HASH)
    assert row["status"] == "refunded"
    assert len(node.mempool) == 0
    assert len(node.sealed) == posts_before  # nothing new was broadcast


@pytest.mark.asyncio
async def test_p1c_drain_never_releases_an_intent_carrying_row(monitor_env, node, monkeypatch):
    """The drain guard: a non-over-cap 'pending' row carrying a refund
    intent belongs to the refund lane — the release path must never be
    re-driven for it (a release racing a half-completed refund is the
    double-compensation shape)."""
    from apps.wallet.tests.test_withdraw_over_cap_4234 import UNDER_CAP_ETH

    _withdrawal(UNDER_CAP_ETH, status="pending")
    bridge_db.set_withdrawal_refund_intent(HASH, "0x" + "42" * 32, "{}", expected_statuses={"pending"})

    releases = []

    async def spy_release(*args, **kwargs):
        releases.append(args)

    monkeypatch.setattr(monitor_env, "_release_eth_for_withdrawal", spy_release)
    await monitor_env._drain_pending_releases()
    assert releases == []


@pytest.mark.asyncio
async def test_p3_timeout_park_is_resumed_with_same_envelope(monitor_env, node):
    """150112 follow-up: the POST times out after acceptance — the row parks
    'failed' with the envelope recorded, and a later pass finishes exactly
    that envelope instead of leaving the AIT unreturned for the operator."""
    _over_cap(status="pending")
    node.timeout = True
    await monitor_env._drain_pending_releases()
    parked = get(HASH)
    assert parked["status"] == "failed"
    assert parked["refund_tx_hash"]  # intent landed before the POST

    # the node accepts again — the resume pass finishes the same envelope
    await monitor_env._resume_interrupted_refunds(1000)
    row = get(HASH)
    posts = list(node.mempool.values())
    nonces = {p["nonce"] for p in posts}
    # #5109: pooled is not refunded — the seal completes the row below
    assert row["status"] != "refunded"
    assert len(posts) == 1  # the mempool holds exactly the one envelope
    assert len(nonces) == 1
    assert row["refund_tx_hash"] == _h(posts[0])
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    assert get(HASH)["status"] == "refunded"


@pytest.mark.asyncio
async def test_p3b_failed_row_without_intent_is_redriven_5067(monitor_env, node):
    """#5067 supersedes the #5011-era caution this pin originally encoded
    ("a 'failed' row with no recorded refund intent may carry an unresolved
    release outcome — never redriven"). That premise is stale under the
    outcome machinery the withdraw lane has since gained: unverifiable
    release outcomes park in needs_review, and 'failed' is written ONLY
    after the release is proven unsent — so an intent-less 'failed' row is
    always owed its refund, and #5067 has the pass drive exactly that. The
    double-pay shapes are covered by construction elsewhere: the #5092
    adopt-scan proves chain-truth absence before any fresh signature, and
    a legacy hash-only intent is still never re-signed (p4)."""
    _withdrawal(OVER_CAP_ETH, status="failed")
    await monitor_env._resume_interrupted_refunds(1000)
    # #5109 composed: the re-driven envelope is merely pooled here — 'refunded'
    # means sealed, so the seal leg below completes the row, exactly as the
    # 5011 pins in this file already model.
    assert get(HASH)["status"] != "refunded"
    assert len(list(node.mempool.values())) == 1
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    row = get(HASH)
    assert row["status"] == "refunded"


@pytest.mark.asyncio
async def test_p4_legacy_hash_only_row_is_never_resigned(monitor_env, node):
    """Pre-fix rows carry refund_tx_hash but no envelope. The lane cannot
    re-send bytes it never stored — and must not sign fresh ones blind:
    adopt when the chain proves the refund sealed, otherwise leave the row
    for the operator's probe-driven refund-retry."""
    _withdrawal(OVER_CAP_ETH, status="failed")
    bridge_db.update_withdrawal_status(HASH, "failed", refund_tx_hash="0x" + "42" * 32, expected_statuses={"failed"})

    # absent on chain: no re-sign, no POST, row untouched
    await monitor_env._resume_interrupted_refunds(1000)
    assert list(node.mempool.values()) == []
    assert get(HASH)["status"] == "failed"

    # sealed on chain: adopt without any POST
    node.sealed["0x" + "42" * 32] = {}
    await monitor_env._resume_interrupted_refunds(1000)
    row = get(HASH)
    assert row["status"] == "refunded"
    assert list(node.mempool.values()) == []


@pytest.mark.asyncio
async def test_control_uninterrupted_refund_posts_once(monitor_env, node):
    """Control: a clean over-cap refund — one POST, intent recorded, and
    (#5109) 'refunded' only once the envelope seals."""
    _over_cap(status="pending")
    await monitor_env._drain_pending_releases()
    row = get(HASH)
    posts = list(node.mempool.values())
    assert len(posts) == 1
    assert row["refund_tx_hash"] == _h(posts[0])
    # the fix persists the signed envelope beside the hash
    env = row.get("refund_envelope")
    assert env and json.loads(env)["nonce"] == posts[0]["nonce"]
    # #5109: admission is not payment — the row is in flight, not refunded
    assert row["status"] != "refunded"
    node.seal_all()
    await monitor_env._resume_interrupted_refunds(1000)
    assert get(HASH)["status"] == "refunded"
