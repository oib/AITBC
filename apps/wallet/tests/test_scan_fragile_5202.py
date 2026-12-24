"""#5202 AUDIT-WALLET-RELEASE-SCAN-FRAGILE-1 — the first-release scan must
survive a flaky ETH endpoint, and sales the wallet has seen from the
start need no scan at all.

The auditor verbatim: "each sale now needs 300 to 600 ETH calls in a row,
and one failed call starts the search over". Wanted: a failed block is
tried again; the search is shorter for sales the wallet has seen from
the start — "a sale sealed after the service started cannot have been
paid by an earlier run"; a test with an endpoint that fails now and then.

Scan-level pins drive scan_first_release_evidence directly against a
scripted rpc — the first direct harness for the primitive.
"""

from __future__ import annotations

import time

import pytest

from wallet_app.bridge.bridge_withdraw_shared import scan_first_release_evidence

WALLET = "0x" + "11" * 20
DEST = "0x" + "22" * 20
AMOUNT = 10**15


def _block(num: int, ts: int, txs: list | None = None) -> dict:
    return {"timestamp": hex(ts), "transactions": txs or []}


def _chain(head: int, block_secs: int = 12, now: int | None = None) -> dict[int, dict]:
    """A realistic dense chain — block N sealed N*block_secs before now."""
    now = now or int(time.time())
    return {n: _block(n, now - (head - n) * block_secs) for n in range(head + 1)}


class ScriptedRpc:
    """Endpoint scripting per-call failure patterns.

    fail_once: methods+heights that fail exactly once then succeed — the
    'fails now and then' endpoint the auditor asked for. fail_always:
    never succeed. counts every call for the retry-budget pins."""

    def __init__(self, blocks: dict[int, dict], *, fail_once: set | None = None, fail_always: set | None = None):
        self.blocks = blocks
        self.fail_once = set(fail_once or set())
        self.fail_always = set(fail_always or set())
        self.calls: list[tuple[str, int | None]] = []
        self._failed_once: set = set()

    async def __call__(self, method: str, params: list) -> object:
        num = int(params[0], 16) if method == "eth_getBlockByNumber" else None
        key = (method, num if num is not None else params[0])
        self.calls.append((method, num))
        if key in self.fail_always:
            raise RuntimeError(f"endpoint down for {key}")
        if key in self.fail_once and key not in self._failed_once:
            self._failed_once.add(key)
            raise RuntimeError(f"transient failure for {key}")
        if method == "eth_getBlockByNumber":
            return self.blocks.get(num)
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1"}
        raise AssertionError(f"unexpected rpc {method}")

    def block_fetch_count(self) -> int:
        return sum(1 for m, _ in self.calls if m == "eth_getBlockByNumber")


async def _scan_with_seal(rpc, seal_ts: float | None, **kwargs):
    """Signature-tolerant scan invocation: passes sale_seal_ts only when
    the primitive accepts it, so the pre-fix matrix stays semantic — the
    skip pins then fail on the chain-walk count, not on a TypeError."""
    import inspect

    if seal_ts is not None and "sale_seal_ts" in inspect.signature(scan_first_release_evidence).parameters:
        kwargs["sale_seal_ts"] = seal_ts
    return await scan_first_release_evidence(rpc, **kwargs)


def _scan_kwargs(rpc, head: int, since_ts: int) -> dict:
    return {
        "wallet": WALLET,
        "dest": DEST,
        "amount_wei": AMOUNT,
        "since_ts": since_ts,
        "exclude": frozenset(),
        "head": head,
    }


@pytest.mark.asyncio
async def test_p1_transient_block_failures_scan_completes(monkeypatch):
    """The auditor's defect verbatim: an endpoint that fails now and then.
    Every block fetch fails exactly once — the pre-fix scan dies at the
    first failure and the next poll starts over; the retried scan must
    reach the horizon and prove the chain clean."""
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_withdraw_shared._SCAN_RPC_BACKOFF", 0.0, raising=False
    )  # raising=False: the knob does not exist pre-fix — zeroing it must not turn the matrix into arity noise
    head = 500
    chain = _chain(head)
    now = int(time.time())
    since = now - 3600  # ~300 blocks of walking
    rpc = ScriptedRpc(chain, fail_once={("eth_getBlockByNumber", n) for n in range(head, 100, -1)})
    scan = await scan_first_release_evidence(rpc, **_scan_kwargs(rpc, head, since))
    assert scan["verdict"] == "clean", (
        f"a transiently-flaky endpoint must not defeat the scan — verdict {scan['verdict']}: {scan.get('detail')}"
    )
    # and it really walked: the scan reaches deep blocks, not a trivial pass
    assert scan["scanned"] > 200, f"the scan must honestly reach the horizon, scanned {scan['scanned']}"


@pytest.mark.asyncio
async def test_p2_persistent_failure_still_inconclusive(monkeypatch):
    """Fail-closed is preserved: a block that NEVER answers exhausts the
    retry budget and the scan reports inconclusive — bounded, never a
    hang, never a silent pass."""
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_withdraw_shared._SCAN_RPC_BACKOFF", 0.0, raising=False
    )  # raising=False: the knob does not exist pre-fix — zeroing it must not turn the matrix into arity noise
    head = 500
    chain = _chain(head)
    now = int(time.time())
    rpc = ScriptedRpc(chain, fail_always={("eth_getBlockByNumber", 480)})
    scan = await scan_first_release_evidence(rpc, **_scan_kwargs(rpc, head, now - 3600))
    assert scan["verdict"] == "inconclusive", f"fail-closed must survive retry, got {scan['verdict']}"
    # the retry budget is bounded: block 480 was tried a small fixed number
    # of times, not once (no retry) and not forever
    tries = sum(1 for m, n in rpc.calls if m == "eth_getBlockByNumber" and n == 480)
    assert 2 <= tries <= 5, f"bounded retry means a handful of attempts, got {tries}"


@pytest.mark.asyncio
async def test_p3_sale_sealed_after_service_start_needs_no_scan(monkeypatch):
    """The auditor's second sentence verbatim: a sale sealed after the
    service started cannot have been paid by an earlier run — the sale did
    not exist while any dead timeline lived. The scan must not walk the
    chain at all. The era input is the sale's chain-seal time, not the
    row's created_at: a row re-created from the chain post-restore is
    stamped in-era although the sale predates the start — created_at
    proves nothing."""
    # pin the service start deterministically — the conftest fixture's
    # 2h-ago default works here too, but the era relationship is the pin's
    # whole point, so it is stated rather than inherited
    from wallet_app.bridge import bridge_restore_window as brw

    monkeypatch.setattr(brw, "_SERVICE_START_TS", time.time() - 3600)
    head = 500
    chain = _chain(head)
    now = int(time.time())
    rpc = ScriptedRpc(chain)
    scan = await _scan_with_seal(
        rpc,
        time.time(),  # sealed moments ago — after the pinned start, no dead timeline could have seen it
        **_scan_kwargs(rpc, head, now - 3600),
    )
    assert scan["verdict"] == "clean"
    assert rpc.block_fetch_count() == 0, (
        f"a sale created after service start needs no chain walk — {rpc.block_fetch_count()} blocks fetched"
    )


@pytest.mark.asyncio
async def test_p4_control_restored_era_row_still_scans(monkeypatch):
    """Both-ways control: a sale sealed BEFORE the service start (the
    restore shape) scans exactly as deep as before — the skip never
    swallows genuine ambiguity."""
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_withdraw_shared._SCAN_RPC_BACKOFF", 0.0, raising=False
    )  # raising=False: the knob does not exist pre-fix — zeroing it must not turn the matrix into arity noise
    from wallet_app.bridge import bridge_restore_window as brw

    start = time.time() - 3600  # the service started 1h ago
    monkeypatch.setattr(brw, "_SERVICE_START_TS", start)
    head = 500
    chain = _chain(head)
    now = int(time.time())
    rpc = ScriptedRpc(chain)
    scan = await _scan_with_seal(
        rpc,
        start - 7200,  # sealed 2h before the service start — the restored-era shape
        **_scan_kwargs(rpc, head, now - 3600),
    )
    assert scan["verdict"] == "clean"
    assert rpc.block_fetch_count() > 200, f"a pre-start sale must scan honestly, only {rpc.block_fetch_count()} blocks fetched"


@pytest.mark.asyncio
async def test_p5_skip_does_not_apply_without_seal_ts(monkeypatch):
    """Compatibility control: callers that pass no sale_seal_ts get the
    unmodified scan — the primitive's existing contract is unchanged for
    any lane that cannot prove era."""
    monkeypatch.setattr(
        "wallet_app.bridge.bridge_withdraw_shared._SCAN_RPC_BACKOFF", 0.0, raising=False
    )  # raising=False: the knob does not exist pre-fix — zeroing it must not turn the matrix into arity noise
    head = 500
    chain = _chain(head)
    now = int(time.time())
    rpc = ScriptedRpc(chain)
    scan = await scan_first_release_evidence(rpc, **_scan_kwargs(rpc, head, now - 3600))
    assert scan["verdict"] == "clean"
    assert rpc.block_fetch_count() > 200
