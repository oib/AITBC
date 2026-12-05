"""Task 85 adversarial-review probes for 09eadc5999.

Two defect probes were strict-xfail until fixed:

- a failed remote-head fetch reported sync_lag_blocks == 0 (fabricated
  "synced") because peer_head_divergence returned (None, -1) and
  gap = max(0, -1 - local) collapsed to 0 — fixed by 015fd9ea57's
  DISCONNECTED path.
- the submit_market_transaction GPU_REGISTER branch skipped
  _validate_transaction_admission, so a request-supplied chain_id reached
  mempool.add and minted an unbounded blockchain_mempool_pending_count
  label series — fixed by C18's _require_supported_chain in that branch.

Plus one concurrency consistency check (expected to pass): the gauge must
equal the real pool size at rest after concurrent add/remove/drain/evict.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from prometheus_client import REGISTRY

from aitbc_chain.mempool import DatabaseMempool, InMemoryMempool
from aitbc_chain.sync_manager import ChainSyncState, SyncManager


def _run(coro):
    return asyncio.run(coro)


def _metric_value(name: str, chain_id: str) -> float | None:
    for metric in REGISTRY.collect():
        for sample in metric.samples:
            if sample.name == name and sample.labels.get("chain_id") == chain_id:
                return sample.value
    return None


def _adder_worker(pool, chain: str, stop, errors: list[BaseException], sender: str, prefix: int, nonce_offset: int) -> None:
    try:
        for i in range(200):
            if stop.is_set():
                break
            pool.add(
                {"from": sender, "to": "0xb", "fee": i, "nonce": nonce_offset + i, "signature": "s"},
                chain_id=chain,
                tx_hash=f"0x{prefix:02x}{i:06x}",
            )
    # record, assert later
    except BaseException as e:  # noqa: BLE001
        errors.append(e)


def _remover_worker(pool, chain: str, stop, errors: list[BaseException]) -> None:
    try:
        while not stop.is_set():
            for i in range(200):
                if stop.is_set():
                    break
                pool.remove(f"0x00{i:06x}", chain_id=chain)
    # record, assert later
    except BaseException as e:  # noqa: BLE001
        errors.append(e)


def _drainer_worker(pool, chain: str, stop, errors: list[BaseException]) -> None:
    try:
        while not stop.is_set():
            pool.drain(5, 10**9, chain_id=chain)
    # record, assert later
    except BaseException as e:  # noqa: BLE001
        errors.append(e)


def _evictor_worker(pool, stop, errors: list[BaseException]) -> None:
    try:
        while not stop.is_set():
            pool.evict_expired(0.001)
    # record, assert later
    except BaseException as e:  # noqa: BLE001
        errors.append(e)


class TestGaugeConsistencyUnderConcurrency:
    """Threads adding, removing, draining and evicting on both backends.

    The gauge must equal the real pool size once the workers join -- a
    missed or double-counted refresh would leave a permanent discrepancy.
    """

    def _hammer(self, pool, chain: str, join_timeout: float = 60) -> None:
        stop = threading.Event()
        errors: list[BaseException] = []

        # Distinct senders and disjoint nonce ranges keep the adds free of the
        # mempool's per-(sender, nonce) slot rule -- a collision there is
        # mempool policy noise, not a gauge-consistency signal.
        workers = [
            threading.Thread(target=_adder_worker, args=(pool, chain, stop, errors, "0xaaaa", 0x00, 0), daemon=True),
            threading.Thread(target=_adder_worker, args=(pool, chain, stop, errors, "0xbbbb", 0x10, 1000), daemon=True),
            threading.Thread(target=_remover_worker, args=(pool, chain, stop, errors), daemon=True),
            threading.Thread(target=_drainer_worker, args=(pool, chain, stop, errors), daemon=True),
            threading.Thread(target=_evictor_worker, args=(pool, stop, errors), daemon=True),
        ]
        try:
            for w in workers:
                w.start()
            for w in workers[:2]:
                w.join(timeout=join_timeout)
            assert not any(w.is_alive() for w in workers[:2]), "adders did not finish"
        finally:
            stop.set()
            for w in workers:
                if w.ident is not None:
                    w.join(timeout=join_timeout)
        assert not any(w.is_alive() for w in workers), "workers did not stop"
        assert not errors, f"worker errors: {errors!r}"

    @pytest.mark.parametrize("failure_mode", ["join", "timeout", "start"])
    def test_workers_stop_on_early_exit(self, failure_mode):
        class HammerInterrupted(BaseException):
            pass

        stop = threading.Event()
        workers = []

        class ProbeThread(threading.Thread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.join_attempted = False
                workers.append(self)

            def start(self):
                if failure_mode == "start" and self is workers[1]:
                    raise HammerInterrupted("interrupted start")
                return super().start()

            def join(self, timeout=None):
                if self is workers[0] and not self.join_attempted:
                    self.join_attempted = True
                    if failure_mode == "join":
                        raise HammerInterrupted("interrupted join")
                    if failure_mode == "timeout":
                        return None
                return super().join(timeout)

        pool = SimpleNamespace(
            add=lambda *args, **kwargs: stop.wait(),
            remove=lambda *args, **kwargs: stop.wait(0.001),
            drain=lambda *args, **kwargs: stop.wait(0.001),
            evict_expired=lambda *args, **kwargs: stop.wait(0.001),
        )
        expected = AssertionError if failure_mode == "timeout" else HammerInterrupted
        match = "adders did not finish" if failure_mode == "timeout" else "interrupted"
        try:
            with patch.object(sys.modules[__name__], "threading", SimpleNamespace(Event=lambda: stop, Thread=ProbeThread)):
                with pytest.raises(expected, match=match):
                    self._hammer(pool, "gauge-interrupted", join_timeout=0.2)
            assert stop.is_set()
            assert len(workers) == 5
            assert all(w.daemon for w in workers)
            assert not any(w.is_alive() for w in workers)
        finally:
            # The regression must clean up even when run against the broken mutation.
            stop.set()
            for w in workers:
                if w.ident is not None:
                    threading.Thread.join(w, timeout=1)

    def test_inmemory_gauge_matches_pool_at_rest(self, tmp_path):
        chain = "gauge-conc-mem"
        pool = InMemoryMempool(chain_id=chain)
        self._hammer(pool, chain)
        time.sleep(0.05)
        real = pool.size(chain_id=chain)
        gauge = _metric_value("blockchain_mempool_pending_count", chain)
        assert gauge == float(real), f"gauge {gauge} != pool {real}"

    @pytest.mark.slow
    def test_database_gauge_matches_pool_at_rest(self, tmp_path):
        chain = "gauge-conc-db"
        pool = DatabaseMempool(f"sqlite:///{tmp_path / 'mempool.db'}")
        self._hammer(pool, chain)
        time.sleep(0.05)
        real = pool.size(chain_id=chain)
        gauge = _metric_value("blockchain_mempool_pending_count", chain)
        assert gauge == float(real), f"gauge {gauge} != pool {real}"


class TestSyncLagOnRemoteFailure:
    """A dead peer must not read as 'perfectly synced'.

    peer_head_divergence swallows fetch errors into (None, -1). The tick
    must not publish sync_lag_blocks from an unknown remote height: it
    marks the peer unreachable via sync_peer_reachable and drops the lag
    child series so no stale value looks current.
    """

    def _tick_with_remote(self, monkeypatch, chain: str, remote: int, local: int = 5):
        sm = SyncManager(chains=[chain], own_gossip=False, skip_init_db=True)
        state = ChainSyncState(chain_id=chain)
        chain_sync = MagicMock()
        chain_sync.peer_head_divergence = AsyncMock(return_value=(None, remote))
        chain_sync.get_local_height = MagicMock(return_value=local)
        chain_sync.delta_sync_from = AsyncMock(return_value={"synced": 0})
        state.chain_sync = chain_sync
        sm._chain_states[chain] = state
        with (
            patch.object(sm, "_should_sync_remote", return_value=True),
            patch.object(sm._source_resolver, "get_sync_source", return_value="http://hub"),
        ):
            try:
                _run(sm._tick(chain))
            # the gauge writes happen before any downstream failure
            except Exception:  # noqa: BLE001,S110
                pass

    def test_dead_peer_drops_lag_and_marks_unreachable(self, monkeypatch):
        from aitbc_chain.config import settings

        monkeypatch.setattr(settings, "auto_sync_threshold", 10)
        chain = "gauge-remote-dead"
        # A healthy tick first: lag 7 lands, peer marked reachable.
        self._tick_with_remote(monkeypatch, chain, remote=12)
        assert _metric_value("blockchain_sync_lag_blocks", chain) == 7.0
        assert _metric_value("blockchain_sync_peer_reachable", chain) == 1.0
        # The peer dies (divergence helper returns -1): the lag child series
        # is removed rather than left stale or fabricated to 0, and the
        # reachability gauge reports the dead peer.
        self._tick_with_remote(monkeypatch, chain, remote=-1)
        assert _metric_value("blockchain_sync_lag_blocks", chain) is None
        assert _metric_value("blockchain_sync_peer_reachable", chain) == 0.0

    def test_peer_recovers_publishes_fresh_lag(self, monkeypatch):
        from aitbc_chain.config import settings

        # Keep the recovery tick off the bulk-pull path -- a 15-block gap with
        # the default threshold of 10 would spawn a background task.
        monkeypatch.setattr(settings, "auto_sync_threshold", 100)
        chain = "gauge-remote-recovers"
        self._tick_with_remote(monkeypatch, chain, remote=12)
        self._tick_with_remote(monkeypatch, chain, remote=-1)
        assert _metric_value("blockchain_sync_peer_reachable", chain) == 0.0
        # Peer returns at a new height: reachability flips back and a fresh
        # lag value is published (not the stale 7).
        self._tick_with_remote(monkeypatch, chain, remote=20)
        assert _metric_value("blockchain_sync_peer_reachable", chain) == 1.0
        assert _metric_value("blockchain_sync_lag_blocks", chain) == 15.0

    def test_unknown_remote_at_first_tick_publishes_no_lag(self, monkeypatch):
        chain = "gauge-remote-never-seen"
        self._tick_with_remote(monkeypatch, chain, remote=-1)
        assert _metric_value("blockchain_sync_lag_blocks", chain) is None
        assert _metric_value("blockchain_sync_peer_reachable", chain) == 0.0


class TestMempoolChainLabelCardinality:
    """An unsupported chain_id must never reach the mempool or the gauge.

    submit_market_transaction's GPU_REGISTER branch skips
    _validate_transaction_admission -- the only supported-chain whitelist on
    the public intake -- so a signed request with chain_id='bogus' mints a
    new blockchain_mempool_pending_count{chain_id=...} series. Rate-limited
    (50/min) but unbounded over time: a Prometheus cardinality bomb.
    """

    def test_gpu_register_with_unsupported_chain_mints_no_label(self, monkeypatch, tmp_path):
        from aitbc_chain.rpc import transactions as tx_routes
        from aitbc_chain import mempool as mempool_mod

        chain = "bogus-chain-t85"
        pool = InMemoryMempool(chain_id=chain)
        monkeypatch.setattr(mempool_mod, "get_mempool", lambda: pool)
        monkeypatch.setattr(tx_routes, "verify_transaction_signature", lambda *a, **k: True)
        monkeypatch.setattr(tx_routes, "_refuse_retired_gpu", lambda *a, **k: None)
        monkeypatch.setattr(tx_routes, "_queue_peer_fanout", lambda *a, **k: None)

        request = SimpleNamespace(
            client=SimpleNamespace(host="probe"),
            url=SimpleNamespace(path="/rpc/transactions/market"),
            headers={},
            state=SimpleNamespace(),
        )
        tx = {
            "type": "GPU_REGISTER",
            "chain_id": chain,
            "from": "0xattacker000000000000000000000000000000",
            "to": "0xattacker000000000000000000000000000000",
            "amount": 0,
            "fee": 0,
            "nonce": 0,
            "signature": "0xsigned-by-attacker",
            "payload": {"action": "register", "gpu_id": "g1"},
        }
        try:
            # __wrapped__ bypasses the rate_limit decorator so the probe
            # exercises the route body directly regardless of env.
            _run(tx_routes.submit_market_transaction.__wrapped__(request, tx))
        # the invariant is the pool/label, not the return path
        except Exception:  # noqa: BLE001,S110
            pass

        assert pool.size(chain_id=chain) == 0
        assert _metric_value("blockchain_mempool_pending_count", chain) is None
