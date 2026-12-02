"""Pins for MEM-NETWORK-LEAKS-1 (#3876): API-key-gated unbounded growth.

Covers the three live leak surfaces audited in the issue:

1. ``IslandManager.bridge_requests`` — terminal rows deleted on
   approve/reject, expiry applies to every status, dict is hard-capped.
2. ``IslandManager.join_island`` / ``request_bridge`` — island and chain
   ids validated, per-join chain list and total memberships capped.
3. ``MultiChainManager.chains`` — ERROR entries evicted on stop and on
   retry, chain instances capped, ``chain_id`` format validated, and the
   ``/rpc/chains/start|stop`` handlers reject bad ids with 400.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from aitbc_chain.config import settings
from aitbc_chain.network.island_manager import BridgeRequest, IslandManager
from aitbc_chain.network.multi_chain_manager import (
    ChainInstance,
    ChainStatus,
    ChainType,
    MultiChainManager,
    is_valid_chain_id,
)
from aitbc_chain.rpc.chains import ChainActionRequest, start_chain, stop_chain


def _island_manager() -> IslandManager:
    return IslandManager("test-node", "default-island", "ait-test")


# ---------------------------------------------------------------------------
# bridge_requests bounds
# ---------------------------------------------------------------------------


class TestBridgeRequestBounds:
    def test_approve_deletes_terminal_row(self):
        mgr = _island_manager()
        rid = mgr.request_bridge("island-target-1")
        assert rid
        assert rid in mgr.bridge_requests
        assert mgr.approve_bridge_request(rid) is True
        assert rid not in mgr.bridge_requests
        assert mgr.is_member_of_island("island-target-1")

    def test_reject_deletes_terminal_row(self):
        mgr = _island_manager()
        rid = mgr.request_bridge("island-target-2")
        assert rid
        assert mgr.reject_bridge_request(rid) is True
        assert rid not in mgr.bridge_requests
        assert not mgr.is_member_of_island("island-target-2")

    def test_unknown_request_still_false(self):
        mgr = _island_manager()
        assert mgr.approve_bridge_request("nope") is False
        assert mgr.reject_bridge_request("nope") is False

    def test_expire_covers_non_pending_statuses(self):
        """Rows in ANY status older than bridge_request_expiry are evicted —
        the monitor used to only delete status=='pending'."""
        mgr = _island_manager()
        old = time.time() - 7200
        for status in ("pending", "approved", "rejected"):
            mgr.bridge_requests[f"req-{status}"] = BridgeRequest(
                request_id=f"req-{status}",
                source_island_id="default-island",
                target_island_id="island-x",
                source_node_id="n",
                timestamp=old,
                status=status,
            )
        mgr.bridge_requests["req-fresh"] = BridgeRequest(
            request_id="req-fresh",
            source_island_id="default-island",
            target_island_id="island-y",
            source_node_id="n",
            timestamp=time.time(),
            status="pending",
        )
        evicted = mgr._expire_bridge_requests(time.time())
        assert evicted == 3
        assert list(mgr.bridge_requests) == ["req-fresh"]

    def test_bridge_requests_hard_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(settings, "max_bridge_requests", 3)
        mgr = _island_manager()
        for i in range(6):
            rid = mgr.request_bridge(f"island-cap-{i}")
            assert rid
        assert len(mgr.bridge_requests) == 3

    def test_request_bridge_rejects_invalid_target(self):
        mgr = _island_manager()
        for bad in ("", "../escape", "a/b", "has space", "x" * 200):
            assert mgr.request_bridge(bad) == ""
        assert mgr.bridge_requests == {}


# ---------------------------------------------------------------------------
# join_island bounds
# ---------------------------------------------------------------------------


class TestJoinIslandBounds:
    @pytest.mark.parametrize("bad_id", ["", "../escape", "a/b", "has space", "x" * 200, "a..b"])
    def test_join_rejects_invalid_island_id(self, bad_id):
        mgr = _island_manager()
        assert mgr.join_island(bad_id, "name", "ait-chain") is False
        assert not mgr.is_member_of_island(bad_id)

    def test_join_rejects_invalid_chain_id(self):
        mgr = _island_manager()
        assert mgr.join_island("island-ok", "name", "../escape") is False
        assert mgr.join_island("island-ok2", "name", ["ait-ok", "bad/id"]) is False
        assert not mgr.is_member_of_island("island-ok")
        assert not mgr.is_member_of_island("island-ok2")

    def test_join_caps_chain_id_count(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(settings, "max_island_chain_ids", 2)
        mgr = _island_manager()
        assert mgr.join_island("island-many", "name", ["c1", "c2"]) is True
        mgr2 = _island_manager()
        assert mgr2.join_island("island-many", "name", ["c1", "c2", "c3"]) is False

    def test_join_caps_total_memberships(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(settings, "max_island_memberships", 2)
        mgr = _island_manager()
        assert mgr.join_island("island-a", "a", "ait-a") is True
        # default island + island-a == cap of 2
        assert mgr.join_island("island-b", "b", "ait-b") is False
        assert not mgr.is_member_of_island("island-b")


# ---------------------------------------------------------------------------
# MultiChainManager bounds
# ---------------------------------------------------------------------------


def _mgr(tmp_path: Path) -> MultiChainManager:
    return MultiChainManager(
        default_chain_id="default-chain",
        base_db_path=tmp_path / "chain.db",
        base_rpc_port=18202,
        base_p2p_port=18007,
    )


class TestChainIdValidation:
    @pytest.mark.parametrize("bad", ["", "../escape", "a/b", "a\\b", "has space", "x" * 200, "a..b"])
    def test_invalid_chain_ids(self, bad):
        assert is_valid_chain_id(bad) is False

    @pytest.mark.parametrize("good", ["ait-chain", "ait-1a2b3c4d", "bridge-deadbeef", "chain.with.dots", "c_1"])
    def test_valid_chain_ids(self, good):
        assert is_valid_chain_id(good) is True

    @pytest.mark.asyncio
    async def test_start_chain_rejects_invalid_id(self, tmp_path: Path):
        mgr = _mgr(tmp_path)
        assert await mgr.start_chain("../evil") is False
        assert "../evil" not in mgr.chains


class TestChainEntryEviction:
    @pytest.mark.asyncio
    async def test_stop_chain_evicts_error_entry(self, tmp_path: Path):
        mgr = _mgr(tmp_path)
        mgr.chains["bad-chain"] = ChainInstance(
            chain_id="bad-chain",
            chain_type=ChainType.MICRO,
            status=ChainStatus.ERROR,
            db_path=tmp_path / "bad-chain" / "chain.db",
            rpc_port=1,
            p2p_port=2,
            error_message="boom",
        )
        with patch("aitbc_chain.network.multi_chain_manager.shutdown_db") as mock_shutdown:
            assert await mgr.stop_chain("bad-chain") is True
        mock_shutdown.assert_called_once_with("bad-chain")
        assert "bad-chain" not in mgr.chains

    @pytest.mark.asyncio
    async def test_failed_start_leaves_evictable_error_then_retry_eviction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """ERROR rows blocked every retry forever; a second start must evict
        the stale ERROR entry before retrying."""
        monkeypatch.setattr(settings, "multi_chain_start_max_retries", 1)
        monkeypatch.setattr(settings, "multi_chain_start_base_delay", 0.0)
        mgr = _mgr(tmp_path)
        with (
            patch("aitbc_chain.network.multi_chain_manager.init_db", side_effect=OSError("no db")),
            patch("aitbc_chain.network.multi_chain_manager.shutdown_db"),
        ):
            assert await mgr.start_chain("flaky-chain") is False
            assert mgr.chains["flaky-chain"].status == ChainStatus.ERROR
            # Second attempt: stale ERROR evicted, fresh attempt also fails
            assert await mgr.start_chain("flaky-chain") is False
        assert mgr.chains["flaky-chain"].status == ChainStatus.ERROR

    @pytest.mark.asyncio
    async def test_chain_instances_cap_evicts_terminal_only(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(settings, "max_chain_instances", 3)
        mgr = _mgr(tmp_path)
        for i in range(4):
            mgr.chains[f"old-{i}"] = ChainInstance(
                chain_id=f"old-{i}",
                chain_type=ChainType.MICRO,
                status=ChainStatus.STOPPED,
                db_path=tmp_path / f"old-{i}" / "chain.db",
                rpc_port=100 + i,
                p2p_port=200 + i,
                stopped_at=float(i),
            )
        # default + 4 stopped = 5 > cap 3 → evict 2 oldest terminal
        mgr._enforce_chain_cap()
        remaining = set(mgr.chains)
        assert "default-chain" in remaining
        assert "old-0" not in remaining
        assert "old-1" not in remaining
        assert {"old-2", "old-3"} <= remaining


# ---------------------------------------------------------------------------
# RPC handler validation
# ---------------------------------------------------------------------------


class TestChainRpcValidation:
    @pytest.mark.asyncio
    async def test_start_chain_rejects_bad_id_with_400(self):
        mgr = MagicMock()
        mgr.start_chain = AsyncMock()
        with (
            patch("aitbc_chain.rpc.chains.get_multi_chain_manager", return_value=mgr),
            pytest.raises(HTTPException) as exc,
        ):
            await start_chain(ChainActionRequest(chain_id="../escape"))
        assert exc.value.status_code == 400
        mgr.start_chain.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_chain_rejects_bad_id_with_400(self):
        mgr = MagicMock()
        mgr.stop_chain = AsyncMock()
        with (
            patch("aitbc_chain.rpc.chains.get_multi_chain_manager", return_value=mgr),
            pytest.raises(HTTPException) as exc,
        ):
            await stop_chain(ChainActionRequest(chain_id="a/b"))
        assert exc.value.status_code == 400
        mgr.stop_chain.assert_not_awaited()
