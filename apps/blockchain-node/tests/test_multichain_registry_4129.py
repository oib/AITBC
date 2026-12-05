"""Pins for MULTICHAIN-MANAGER-PER-WORKER-STATE-1 (#4129).

``aitbc-blockchain-rpc`` runs ``uvicorn --workers 2`` — every worker used
to keep its own ``MultiChainManager.chains`` map, so ``/rpc/chains/*``
answered differently per worker and a "stopped" chain kept its proposer
alive on the worker that owned it. The shared flock-guarded registry file
(``multi-chain-registry.json`` beside the chain DBs) is now the source of
truth; ``owner_pid`` records which process drives each proposer and a
reconcile loop applies remote STOPPING transitions.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aitbc_chain.network import multi_chain_manager as mcm
from aitbc_chain.network.multi_chain_manager import MultiChainManager


def _mgr(base_db_path: Path, rpc_port: int = 18202, p2p_port: int = 18007) -> MultiChainManager:
    return MultiChainManager(
        default_chain_id="default-chain",
        base_db_path=base_db_path,
        base_rpc_port=rpc_port,
        base_p2p_port=p2p_port,
    )


def _proposer_mock() -> MagicMock:
    proposer = MagicMock()
    proposer.start = AsyncMock()
    proposer.stop = AsyncMock()
    return proposer


def _registry_file(base_db_path: Path) -> Path:
    return base_db_path.parent / mcm._REGISTRY_FILE_NAME


def _load_registry(base_db_path: Path) -> dict:
    return json.loads(_registry_file(base_db_path).read_text())


class TestSharedRegistryAcrossWorkers:
    @pytest.mark.asyncio
    async def test_peer_worker_sees_started_chain(self, tmp_path: Path):
        """Worker B lists a chain worker A started — the audit's flapping GET."""
        base_db = tmp_path / "chain.db"
        worker_a = _mgr(base_db)
        worker_b = _mgr(base_db)
        proposer = _proposer_mock()
        with (
            patch.object(mcm, "init_db"),
            patch.object(mcm, "PoAProposer", return_value=proposer),
            patch.object(mcm, "shutdown_db"),
        ):
            assert await worker_a.start_chain("chain-x") is True
        ids_a = {c.chain_id for c in worker_a.get_all_chains()}
        ids_b = {c.chain_id for c in worker_b.get_all_chains()}
        assert ids_a == ids_b == {"default-chain", "chain-x"}
        status_b = worker_b.get_chain_status("chain-x")
        assert status_b is not None and status_b.status.value == "running"

    @pytest.mark.asyncio
    async def test_peer_cannot_double_start(self, tmp_path: Path):
        """A second worker's start for a live chain is refused, not duplicated."""
        base_db = tmp_path / "chain.db"
        worker_a = _mgr(base_db)
        worker_b = _mgr(base_db)
        proposer_a = _proposer_mock()
        proposer_b = _proposer_mock()
        with (
            patch.object(mcm, "init_db"),
            patch.object(mcm, "PoAProposer", return_value=proposer_a),
            patch.object(mcm, "shutdown_db"),
        ):
            assert await worker_a.start_chain("chain-y") is True
        with (
            patch.object(mcm, "init_db"),
            patch.object(mcm, "PoAProposer", return_value=proposer_b),
            patch.object(mcm, "shutdown_db"),
        ):
            assert await worker_b.start_chain("chain-y") is False
        proposer_b.start.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_remote_stop_is_applied_by_owner(self, tmp_path: Path):
        """stop on worker B writes STOPPING; worker A's reconcile kills the
        proposer and confirms STOPPED — B's call returns True only after."""
        base_db = tmp_path / "chain.db"
        worker_a = _mgr(base_db)
        worker_b = _mgr(base_db)
        proposer = _proposer_mock()
        shutdown_db = MagicMock()
        with (
            patch.object(mcm, "init_db"),
            patch.object(mcm, "PoAProposer", return_value=proposer),
            patch.object(mcm, "shutdown_db", shutdown_db),
            patch.object(MultiChainManager, "_registry_interval", return_value=0.1),
        ):
            assert await worker_a.start_chain("chain-z") is True
            # Re-own the row to a different live pid so worker B takes the
            # remote-stop path (in production each uvicorn worker has its own).
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                reg = _load_registry(base_db)
                reg["chains"]["chain-z"]["owner_pid"] = sleeper.pid
                _registry_file(base_db).write_text(json.dumps(reg))

                async def reconcile_a() -> None:
                    # Let B publish STOPPING first, then apply it as the owner.
                    await asyncio.sleep(0.3)
                    await worker_a._registry_reconcile()

                task = asyncio.create_task(reconcile_a())
                try:
                    assert await worker_b.stop_chain("chain-z") is True
                finally:
                    await task
            finally:
                sleeper.kill()
                sleeper.wait()
        proposer.stop.assert_awaited_once()
        entry = _load_registry(base_db)["chains"]["chain-z"]
        assert entry["status"] == "stopped"
        # Worker B never held the proposer — its mirror shows no consensus.
        mirror_b = worker_b.chains["chain-z"]
        assert mirror_b._consensus is None

    @pytest.mark.asyncio
    async def test_dead_owner_row_marked_error(self, tmp_path: Path):
        """A RUNNING row whose owner_pid is dead becomes ERROR on reconcile."""
        base_db = tmp_path / "chain.db"
        worker = _mgr(base_db)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        reg = _load_registry(base_db)
        reg["chains"]["ghost-chain"] = {
            "chain_type": "micro",
            "status": "running",
            "rpc_port": 18300,
            "p2p_port": 18100,
            "started_at": 1.0,
            "stopped_at": None,
            "error_message": None,
            "owner_pid": dead.pid,
        }
        _registry_file(base_db).write_text(json.dumps(reg))
        await worker._registry_reconcile()
        status = worker.get_chain_status("ghost-chain")
        assert status is not None and status.status.value == "error"
        assert "owner process exited" in (status.error_message or "")
