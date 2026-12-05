"""
Multi-Chain Manager
Manages parallel bilateral/micro-chains running alongside the default chain
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from sqlmodel import select
from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.network.port_allocator import PortAllocator

from ..base_models import Block
from ..config import ProposerConfig, settings
from ..consensus.poa import PoAProposer
from ..database import init_db, session_scope, shutdown_db
from ..gossip import gossip_broker

logger = get_logger(__name__)

# chain_id becomes a directory name under the data dir
# (``<base>/parent/<chain_id>/chain.db``) and a key in the shared chains
# map, so API-keyed /rpc/chains/start callers must not mint traversal
# strings or unbounded keys (#3876 MEM-NETWORK-LEAKS-1). Same conservative
# charset as IslandManager's island ids: alnum start, then
# alnum/./_/- — covers ``ait-<island8>``, ``bridge-<island8>`` and dotted
# ids while rejecting ``/``, ``\``, whitespace and ``..`` tricks.
_CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def is_valid_chain_id(chain_id: str) -> bool:
    """True when *chain_id* is a bounded, path-safe chain identifier."""
    return isinstance(chain_id, str) and bool(_CHAIN_ID_RE.match(chain_id)) and ".." not in chain_id


class ChainType(Enum):
    """Chain instance type"""

    DEFAULT = "default"
    BILATERAL = "bilateral"
    MICRO = "micro"


class ChainStatus(Enum):
    """Chain instance status"""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


@dataclass
class ChainInstance:
    """Represents a chain instance"""

    chain_id: str
    chain_type: ChainType
    status: ChainStatus
    db_path: Path
    rpc_port: int
    p2p_port: int
    started_at: float | None = None
    stopped_at: float | None = None
    error_message: str | None = None
    # Dynamic attributes added at runtime
    _consensus: Any = field(default=None, init=False, repr=False)


# ---------------------------------------------------------------------------
# Shared chain registry (#4129)
#
# ``aitbc-blockchain-rpc`` runs ``--workers 2``: every worker used to keep
# its own ``self.chains`` map, so ``/rpc/chains/start|stop|list`` answered
# differently depending on which worker served the request — a "stopped"
# chain kept its proposer alive on the worker that owned it. The registry
# is a small flock-guarded JSON file beside the chain databases and is the
# single source of truth every worker merges into ``self.chains``.
#
# Proposer lifecycles stay per-process: the worker that ran ``start_chain``
# records itself as ``owner_pid`` and its reconcile loop applies
# STOPPING/STOPPED transitions. Peers can read state and request stops but
# cannot kill a remote proposer directly — ``stop_chain`` on a non-owner
# writes STOPPING and waits for the owner's reconcile to confirm.
# ---------------------------------------------------------------------------

_REGISTRY_FILE_NAME = "multi-chain-registry.json"
# #4198: the flock must live on a file that is NEVER os.replace'd — the
# data file itself was locked and then atomically swapped, so two
# processes could each hold "exclusive" locks on different inodes and lose
# reservations. The lock file is create-only and persists for the life of
# the data dir.
_REGISTRY_LOCK_NAME = "multi-chain-registry.lock"
_REGISTRY_VERSION = 1

# Registry status strings (ChainStatus values) that mean "someone is or
# will be driving this chain" — used by start/stop admission checks.
_REGISTRY_LIVE = (ChainStatus.STARTING.value, ChainStatus.RUNNING.value, ChainStatus.STOPPING.value)


_T = TypeVar("_T")


def _pid_alive(pid: int | None) -> bool:
    """True while *pid* exists on this host (MCM peers share the host)."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # EPERM means the process exists; anything else is ambiguous —
        # assume alive so a live owner is never declared dead.
        return True
    return True


class MultiChainManager:
    """Manages parallel chain instances"""

    def __init__(
        self,
        default_chain_id: str,
        base_db_path: Path,
        base_rpc_port: int = 8202,
        base_p2p_port: int = 8200,
        port_allocator: PortAllocator | None = None,
    ) -> None:
        self.default_chain_id = default_chain_id
        self.base_db_path = base_db_path
        self.base_rpc_port = base_rpc_port
        self.base_p2p_port = base_p2p_port
        self.chains: dict[str, ChainInstance] = {}
        self.running = False
        # Shared-registry bookkeeping (#4129): mtime cache for
        # _sync_from_registry and the set of chain ids whose local mirror
        # entry was created from a registry row owned by another process.
        self._registry_mtime: float | None = None
        self._remote_chain_ids: set[str] = set()
        # Use provided PortAllocator or create one from config
        if port_allocator is not None:
            self._port_allocator = port_allocator
        else:
            self._port_allocator = PortAllocator(
                base_rpc_port=base_rpc_port,
                base_p2p_port=base_p2p_port,
                port_offsets=getattr(settings, "chain_port_offsets", ""),
            )
        self._initialize_default_chain()

    def _initialize_default_chain(self) -> None:
        """Initialize the default chain instance"""
        # Default chain always uses base ports (offset 0)
        rpc_port, p2p_port = self._port_allocator.get_ports(self.default_chain_id)
        self.chains[self.default_chain_id] = ChainInstance(
            chain_id=self.default_chain_id,
            chain_type=ChainType.DEFAULT,
            status=ChainStatus.RUNNING,
            db_path=self.base_db_path,
            rpc_port=rpc_port,
            p2p_port=p2p_port,
            started_at=time.time(),
        )
        logger.info("Initialized default chain: %s (rpc: %s, p2p: %s)", self.default_chain_id, rpc_port, p2p_port)
        # Publish the default chain so every worker's /rpc/chains listing
        # agrees (#4129). setdefault keeps the first writer's started_at.
        self._registry_mutate(
            lambda data: (
                data["chains"].setdefault(
                    self.default_chain_id,
                    {
                        "chain_type": ChainType.DEFAULT.value,
                        "status": ChainStatus.RUNNING.value,
                        "rpc_port": rpc_port,
                        "p2p_port": p2p_port,
                        "started_at": self.chains[self.default_chain_id].started_at,
                        "stopped_at": None,
                        "error_message": None,
                        "owner_pid": None,
                    },
                )
                or True
            )
        )

    # -- shared registry IO -------------------------------------------------

    def _registry_interval(self) -> float:
        return float(getattr(settings, "multi_chain_registry_interval", 2.0))

    def _registry_path(self) -> Path:
        return self.base_db_path.parent / _REGISTRY_FILE_NAME

    def _registry_default(self) -> dict[str, Any]:
        return {
            "version": _REGISTRY_VERSION,
            "next_rpc_port": self.base_rpc_port + 1,
            "next_p2p_port": self.base_p2p_port + 1,
            "chains": {},
        }

    def _load_registry(self) -> dict[str, Any]:
        """Read the registry file; a missing/corrupt file reads as empty."""
        try:
            raw = json.loads(self._registry_path().read_text())
        except (OSError, ValueError):
            return self._registry_default()
        if not isinstance(raw, dict) or not isinstance(raw.get("chains"), dict):
            return self._registry_default()
        data = self._registry_default() | {k: raw[k] for k in ("next_rpc_port", "next_p2p_port") if k in raw}
        data["chains"] = raw["chains"]
        return data

    def _store_registry(self, data: dict[str, Any]) -> None:
        path = self._registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp name per writer (#4198): every process used to share
        # one fixed ``.tmp`` path, so concurrent stores interleaved through
        # the same file. mkstemp + fsync + os.replace keeps the swap atomic.
        fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(data))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self._registry_mtime = None

    @contextlib.contextmanager
    def _registry_lock(self, exclusive: bool) -> Any:
        # Lock the stable sidecar, never the data file — os.replace would
        # swap the inode out from under the flock (#4198).
        path = self._registry_path().with_name(_REGISTRY_LOCK_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _registry_update(self, fn: Callable[[dict[str, Any]], _T]) -> _T:
        """Run *fn(data)* under the exclusive lock, store, return its result."""
        with self._registry_lock(True):
            data = self._load_registry()
            result = fn(data)
            self._store_registry(data)
            return result

    def _registry_mutate(self, fn: Callable[[dict[str, Any]], Any]) -> bool:
        """Run *fn(data)* under the exclusive lock; store iff it returns truthy."""
        with self._registry_lock(True):
            data = self._load_registry()
            if not fn(data):
                return False
            self._store_registry(data)
            return True

    def _registry_entry_fresh(self, chain_id: str) -> dict[str, Any] | None:
        """Uncached registry lookup — used by the remote-stop poll loop."""
        entry = self._load_registry()["chains"].get(chain_id)
        return entry if isinstance(entry, dict) else None

    def _sync_from_registry(self) -> None:
        """Merge the shared registry into ``self.chains`` when it changed.

        Remote-owned entries become metadata-only mirrors (``_consensus``
        stays None); entries this process owns keep their live proposer.
        Local-only entries (never written to the registry, e.g. test
        fixtures) are left alone.
        """
        path = self._registry_path()
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self._registry_mtime:
            return
        self._registry_mtime = mtime
        chains = self._load_registry()["chains"]
        my_pid = os.getpid()
        for cid, entry in chains.items():
            if not isinstance(entry, dict):
                continue
            inst = self.chains.get(cid)
            if inst is None:
                inst = self._instance_from_entry(cid, entry)
                self.chains[cid] = inst
            else:
                self._update_instance(inst, entry)
            owner = entry.get("owner_pid")
            if owner in (None, my_pid):
                # None = shared/unowned row (the default chain); mine = this
                # process drives the proposer.
                self._remote_chain_ids.discard(cid)
            else:
                self._remote_chain_ids.add(cid)
        # Mirrors of registry rows that vanished (remote eviction) go too.
        for cid in list(self._remote_chain_ids):
            if cid not in chains:
                self.chains.pop(cid, None)
                self._remote_chain_ids.discard(cid)

    @staticmethod
    def _entry_status(entry: dict[str, Any]) -> ChainStatus:
        try:
            return ChainStatus(entry.get("status", ChainStatus.STOPPED.value))
        except ValueError:
            return ChainStatus.STOPPED

    @staticmethod
    def _entry_type(entry: dict[str, Any]) -> ChainType:
        try:
            return ChainType(entry.get("chain_type", ChainType.MICRO.value))
        except ValueError:
            return ChainType.MICRO

    def _instance_from_entry(self, chain_id: str, entry: dict[str, Any]) -> ChainInstance:
        return ChainInstance(
            chain_id=chain_id,
            chain_type=self._entry_type(entry),
            status=self._entry_status(entry),
            db_path=self.base_db_path.parent / chain_id / "chain.db",
            rpc_port=int(entry.get("rpc_port") or 0),
            p2p_port=int(entry.get("p2p_port") or 0),
            started_at=entry.get("started_at"),
            stopped_at=entry.get("stopped_at"),
            error_message=entry.get("error_message"),
        )

    def _update_instance(self, inst: ChainInstance, entry: dict[str, Any]) -> None:
        """Refresh registry-owned fields; ``_consensus`` stays untouched."""
        inst.chain_type = self._entry_type(entry)
        inst.status = self._entry_status(entry)
        inst.rpc_port = int(entry.get("rpc_port") or inst.rpc_port)
        inst.p2p_port = int(entry.get("p2p_port") or inst.p2p_port)
        inst.started_at = entry.get("started_at")
        inst.stopped_at = entry.get("stopped_at")
        inst.error_message = entry.get("error_message")

    def _registry_reserve(self, chain_id: str, chain_type: ChainType) -> tuple[int, int] | None:
        """Atomically check-and-reserve a chain slot in the registry.

        Returns ``(rpc_port, p2p_port)`` when the caller may proceed, or
        ``None`` when a live or STOPPED entry already exists. Stale ERROR
        entries are evicted inside the same lock so a retry cannot race a
        peer's reservation.
        """

        def mut(data: dict[str, Any]) -> tuple[int, int] | None:
            chains = data["chains"]
            existing = chains.get(chain_id)
            if existing is not None:
                status = existing.get("status")
                if status == ChainStatus.ERROR.value:
                    del chains[chain_id]
                elif status in _REGISTRY_LIVE or status == ChainStatus.STOPPED.value:
                    return None
            if self._port_allocator.has_per_chain_offsets():
                rpc_port, p2p_port = self._port_allocator.get_ports(chain_id)
            else:
                rpc_port = int(data.get("next_rpc_port") or self.base_rpc_port + 1)
                p2p_port = int(data.get("next_p2p_port") or self.base_p2p_port + 1)
                data["next_rpc_port"] = rpc_port + 1
                data["next_p2p_port"] = p2p_port + 1
            chains[chain_id] = {
                "chain_type": chain_type.value,
                "status": ChainStatus.STARTING.value,
                "rpc_port": rpc_port,
                "p2p_port": p2p_port,
                "started_at": None,
                "stopped_at": None,
                "error_message": None,
                "owner_pid": os.getpid(),
            }
            return (rpc_port, p2p_port)

        return self._registry_update(mut)

    def _allocate_ports(self, chain_id: str) -> tuple[int, int]:
        """Allocate ports for a new chain instance via PortAllocator.

        Falls back to naive incrementing if PortAllocator has no per-chain
        offsets configured (backward compat with pre-v0.6.4 behavior).
        """
        if self._port_allocator.has_per_chain_offsets():
            return self._port_allocator.get_ports(chain_id)
        # No offsets configured — naive incrementing, but the counters live
        # in the shared registry so two workers cannot pick the same pair
        # (#4129).

        def mut(data: dict[str, Any]) -> tuple[int, int]:
            rpc_port = int(data.get("next_rpc_port") or self.base_rpc_port + 1)
            p2p_port = int(data.get("next_p2p_port") or self.base_p2p_port + 1)
            data["next_rpc_port"] = rpc_port + 1
            data["next_p2p_port"] = p2p_port + 1
            return (rpc_port, p2p_port)

        return self._registry_update(mut)

    def _proposer_config(self, chain_id: str) -> ProposerConfig:
        """Build a ProposerConfig for a chain instance"""
        return ProposerConfig(
            chain_id=chain_id,
            proposer_id=settings.proposer_id,
            interval_seconds=settings.block_time_seconds,
            max_block_size_bytes=settings.max_block_size_bytes,
            max_txs_per_block=settings.max_txs_per_block,
            default_peer_rpc_url=settings.default_peer_rpc_url,
        )

    async def start_chain(self, chain_id: str, chain_type: ChainType = ChainType.MICRO) -> bool:
        """
        Start a new chain instance with retry/backoff.

        Uses multi_chain_start_* config settings for retry behavior.
        Main chain (default) should be started separately and fails fast;
        secondary chains retry with exponential backoff.

        Args:
            chain_id: Unique identifier for the chain
            chain_type: Type of chain (BILATERAL or MICRO)

        Returns:
            True if successful, False otherwise
        """
        if not is_valid_chain_id(chain_id):
            logger.warning("Refusing to start chain with invalid chain_id %r", chain_id)
            return False
        self._sync_from_registry()
        existing = self.chains.get(chain_id)
        if existing is not None:
            if existing.status == ChainStatus.ERROR:
                # A failed start leaves a dead ERROR row that would block
                # every retry forever — evict it and let this start proceed
                # (#3876 MEM-NETWORK-LEAKS-1).
                self._evict_chain(chain_id)
            else:
                logger.warning("Chain %s already exists", chain_id)
                return False
        if chain_id == self.default_chain_id:
            logger.warning("Cannot start default chain (already running)")
            return False
        self._enforce_chain_cap()
        # Reserve the slot in the shared registry under the exclusive lock —
        # a peer worker cannot start the same chain between our check and
        # our write (#4129).
        reserved = self._registry_reserve(chain_id, chain_type)
        if reserved is None:
            logger.warning("Chain %s already exists (registry)", chain_id)
            return False
        rpc_port, p2p_port = reserved
        db_path = self.base_db_path.parent / chain_id / "chain.db"
        chain = ChainInstance(
            chain_id=chain_id,
            chain_type=chain_type,
            status=ChainStatus.STARTING,
            db_path=db_path,
            rpc_port=rpc_port,
            p2p_port=p2p_port,
        )
        self.chains[chain_id] = chain
        self._remote_chain_ids.discard(chain_id)
        return await self._run_chain_start(chain, chain_id, chain_type, rpc_port, p2p_port)

    async def _run_chain_start(
        self,
        chain: ChainInstance,
        chain_id: str,
        chain_type: ChainType,
        rpc_port: int,
        p2p_port: int,
    ) -> bool:
        """Drive the start retry/backoff loop for a reserved chain slot."""
        max_retries = getattr(settings, "multi_chain_start_max_retries", 3)
        base_delay = getattr(settings, "multi_chain_start_base_delay", 2.0)
        max_delay = getattr(settings, "multi_chain_start_max_delay", 30.0)
        backoff_multiplier = getattr(settings, "multi_chain_start_backoff_multiplier", 2.0)

        delay = base_delay
        last_error: str = ""
        for attempt in range(1, max_retries + 1):
            try:
                return await self._attempt_chain_start(chain, chain_id, chain_type, rpc_port, p2p_port, attempt)
            except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
                last_error = str(e)
                logger.warning(
                    "Failed to start chain %s (attempt %s/%s): %s",
                    chain_id,
                    attempt,
                    max_retries,
                    e,
                )
                if attempt < max_retries:
                    logger.info("Retrying chain %s start in %.1fs...", chain_id, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * backoff_multiplier, max_delay)
                # Clean up partial state before retry
                try:
                    shutdown_db(chain_id)
                # cleanup failure must not mask the start error
                except Exception as e:  # noqa: BLE001
                    logger.debug("shutdown_db during chain retry cleanup failed: %s", type(e).__name__)

        chain.status = ChainStatus.ERROR
        chain.error_message = last_error
        self._registry_mark_error(chain_id, last_error)
        logger.error("Failed to start chain %s after %s attempts: %s", chain_id, max_retries, last_error)
        return False

    async def _attempt_chain_start(
        self,
        chain: ChainInstance,
        chain_id: str,
        chain_type: ChainType,
        rpc_port: int,
        p2p_port: int,
        attempt: int,
    ) -> bool:
        """One start attempt: db init + proposer start + RUNNING publish."""
        db_path = chain.db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)

        # Initialize the chain database using the actual database layer
        init_db(chain_id)

        # Start the PoA proposer for block production on this chain
        proposer_config = self._proposer_config(chain_id)
        consensus = PoAProposer(
            config=proposer_config,
            session_factory=lambda cid=chain_id: session_scope(cid),  # type: ignore[misc]
        )
        await consensus.start()

        chain._consensus = consensus
        chain.status = ChainStatus.RUNNING
        chain.started_at = time.time()
        # Publish RUNNING only if the slot is still ours — a peer
        # may have requested STOPPING while the proposer started
        # (#4129). Losing the CAS means honor the stop instead.
        if not self._registry_mark_running(chain_id):
            await self._abort_started_chain(chain, chain_id, consensus)
            return False
        logger.info(
            "Started chain %s (type: %s, rpc: %s, p2p: %s, attempt: %s)",
            chain_id,
            chain_type.value,
            rpc_port,
            p2p_port,
            attempt,
        )
        return True

    async def _abort_started_chain(self, chain: ChainInstance, chain_id: str, consensus: PoAProposer) -> None:
        """Undo a just-started proposer after losing the RUNNING CAS."""
        try:
            await asyncio.wait_for(consensus.stop(), timeout=float(getattr(settings, "chain_shutdown_timeout", 10)))
        # best-effort stop on a just-started proposer
        except Exception as e:  # noqa: BLE001
            logger.debug("proposer stop after lost start CAS failed: %s", e)
        chain._consensus = None
        chain.status = ChainStatus.STOPPED
        chain.stopped_at = time.time()
        self._registry_mark_stopped(chain_id)
        try:
            shutdown_db(chain_id)
        # cleanup failure must not mask the start result
        except Exception as e:  # noqa: BLE001
            logger.debug("shutdown_db after lost start CAS failed: %s", type(e).__name__)
        logger.info("Chain %s start lost to a concurrent stop request", chain_id)

    # -- registry status markers -------------------------------------------

    def _registry_mark_running(self, chain_id: str) -> bool:
        """STARTING → RUNNING, only while the slot is still STARTING."""

        def mut(data: dict[str, Any]) -> bool:
            entry = data["chains"].get(chain_id)
            if entry is None or entry.get("status") != ChainStatus.STARTING.value:
                return False
            entry["status"] = ChainStatus.RUNNING.value
            entry["started_at"] = time.time()
            return True

        return self._registry_mutate(mut)

    def _registry_mark_stopped(self, chain_id: str) -> bool:
        def mut(data: dict[str, Any]) -> bool:
            entry = data["chains"].get(chain_id)
            if entry is None:
                return False
            entry["status"] = ChainStatus.STOPPED.value
            entry["stopped_at"] = time.time()
            return True

        return self._registry_mutate(mut)

    def _registry_mark_error(self, chain_id: str, message: str) -> bool:
        def mut(data: dict[str, Any]) -> bool:
            entry = data["chains"].get(chain_id)
            if entry is None:
                return False
            entry["status"] = ChainStatus.ERROR.value
            entry["error_message"] = message
            return True

        return self._registry_mutate(mut)

    def _registry_mark_stopping(self, chain_id: str) -> bool:
        def mut(data: dict[str, Any]) -> bool:
            entry = data["chains"].get(chain_id)
            if entry is None or entry.get("status") not in _REGISTRY_LIVE:
                return False
            entry["status"] = ChainStatus.STOPPING.value
            return True

        return self._registry_mutate(mut)

    def _registry_remove(self, chain_id: str) -> bool:
        def mut(data: dict[str, Any]) -> bool:
            return data["chains"].pop(chain_id, None) is not None

        return self._registry_mutate(mut)

    def _evict_chain(self, chain_id: str) -> None:
        """Drop a chain entry from the map and release its database handle.

        Only for terminal entries (ERROR/STOPPED) — never call on a RUNNING
        chain; use ``stop_chain`` for that.
        """
        if chain_id == self.default_chain_id:
            return
        chain = self.chains.pop(chain_id, None)
        self._remote_chain_ids.discard(chain_id)
        if chain is None:
            return
        self._registry_remove(chain_id)
        try:
            shutdown_db(chain_id)
        # eviction must not mask the caller
        except Exception as e:  # noqa: BLE001
            logger.debug("shutdown_db during chain eviction failed: %s", type(e).__name__)
        logger.info("Evicted chain entry %s (status was %s)", chain_id, chain.status.value)

    def _enforce_chain_cap(self) -> None:
        """Bound ``self.chains``: evict oldest terminal entries past the cap.

        RUNNING/STARTING entries are never evicted — the cap only reclaims
        STOPPED/ERROR rows so API-keyed start/stop cycles cannot grow the
        map without limit (#3876).
        """
        max_instances = int(getattr(settings, "max_chain_instances", 32))
        excess = len(self.chains) - max_instances
        if excess <= 0:
            return
        terminal = [
            chain
            for chain in self.chains.values()
            if chain.chain_id != self.default_chain_id and chain.status in (ChainStatus.STOPPED, ChainStatus.ERROR)
        ]
        terminal.sort(key=lambda chain: chain.stopped_at or chain.started_at or 0.0)
        for chain in terminal[:excess]:
            self._evict_chain(chain.chain_id)

    async def stop_chain(self, chain_id: str) -> bool:
        """Stop a chain instance with graceful shutdown timeout.

        Under ``--workers N`` the chain may be owned by a peer worker: this
        worker cannot kill a remote proposer, so it writes STOPPING to the
        shared registry and waits for the owner's reconcile loop to confirm
        (#4129).
        """
        self._sync_from_registry()
        if chain_id not in self.chains:
            logger.warning("Chain %s does not exist", chain_id)
            return False
        if chain_id == self.default_chain_id:
            logger.warning("Cannot stop default chain")
            return False
        chain = self.chains[chain_id]
        if chain.status == ChainStatus.STOPPED:
            logger.warning("Chain %s already stopped", chain_id)
            return False
        if chain.status == ChainStatus.ERROR:
            # A failed start produced no live proposer — drop the entry so
            # ERROR rows cannot accumulate forever (#3876).
            self._evict_chain(chain_id)
            return True
        entry = self._registry_entry_fresh(chain_id) or {}
        owner_pid = entry.get("owner_pid")
        locally_owned = chain._consensus is not None or owner_pid in (None, os.getpid())
        if not locally_owned:
            return await self._request_remote_stop(chain_id, chain, owner_pid)
        chain.status = ChainStatus.STOPPING
        shutdown_timeout = getattr(settings, "chain_shutdown_timeout", 10)
        try:
            if chain._consensus is not None:
                try:
                    await asyncio.wait_for(chain._consensus.stop(), timeout=shutdown_timeout)
                except TimeoutError:
                    logger.warning(
                        "Chain %s consensus stop timed out after %ss, forcing shutdown",
                        chain_id,
                        shutdown_timeout,
                    )
                chain._consensus = None
            shutdown_db(chain_id)
            chain.status = ChainStatus.STOPPED
            chain.stopped_at = time.time()
            self._registry_mark_stopped(chain_id)
            self._sync_from_registry()
            logger.info("Stopped chain %s", chain_id)
            return True
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
            chain.status = ChainStatus.ERROR
            chain.error_message = str(e)
            self._registry_mark_error(chain_id, str(e))
            logger.error("Failed to stop chain %s: %s", chain_id, e)
            return False

    async def _request_remote_stop(self, chain_id: str, chain: ChainInstance, owner_pid: int | None) -> bool:
        """Ask the owning worker to stop *chain_id* via the shared registry.

        The owner applies STOPPING in its reconcile loop; this waits for the
        confirmed STOPPED/ERROR transition. A dead owner needs no request —
        its proposer died with the process, so the row is finalized here.
        """
        if not _pid_alive(owner_pid):
            chain.status = ChainStatus.STOPPED
            chain.stopped_at = time.time()
            self._registry_mark_stopped(chain_id)
            self._sync_from_registry()
            logger.info("Chain %s owner %s is gone — marked stopped", chain_id, owner_pid)
            return True
        if not self._registry_mark_stopping(chain_id):
            # Entry vanished or already terminal — re-read and decide.
            self._sync_from_registry()
            mirror = self.chains.get(chain_id)
            return mirror is None or mirror.status in (ChainStatus.STOPPED, ChainStatus.ERROR)
        chain.status = ChainStatus.STOPPING
        timeout = float(getattr(settings, "chain_shutdown_timeout", 10)) + self._registry_interval() * 4
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, self._registry_interval()))
            entry = self._registry_entry_fresh(chain_id)
            if entry is None or entry.get("status") in (
                ChainStatus.STOPPED.value,
                ChainStatus.ERROR.value,
            ):
                self._sync_from_registry()
                logger.info("Chain %s stopped by owner worker", chain_id)
                return True
        logger.warning("Chain %s stop timed out waiting for owner worker %s", chain_id, owner_pid)
        return False

    async def _stop_local_chain(self, chain_id: str) -> None:
        """Stop this process's proposer for *chain_id* (reconcile path)."""
        chain = self.chains.get(chain_id)
        if chain is None:
            return
        shutdown_timeout = float(getattr(settings, "chain_shutdown_timeout", 10))
        if chain._consensus is not None:
            try:
                await asyncio.wait_for(chain._consensus.stop(), timeout=shutdown_timeout)
            except TimeoutError:
                logger.warning(
                    "Chain %s consensus stop timed out after %ss during reconcile",
                    chain_id,
                    shutdown_timeout,
                )
            chain._consensus = None
        try:
            shutdown_db(chain_id)
        # reconcile must continue past a bad chain db
        except Exception as e:  # noqa: BLE001
            logger.debug("shutdown_db during reconcile failed: %s", type(e).__name__)
        chain.status = ChainStatus.STOPPED
        chain.stopped_at = time.time()

    async def _registry_reconcile(self) -> None:
        """One reconcile pass shared by every MCM process on the host.

        - Marks RUNNING/STARTING rows ERROR when their ``owner_pid`` is dead
          (the proposer died with the process — no adoption, the row is
          honest about it).
        - Applies STOPPING/STOPPED/ERROR transitions to locally owned
          proposers so a peer's ``stop_chain`` actually kills the proposer.
        """
        my_pid = os.getpid()
        data = self._load_registry()
        chains = data.get("chains", {})
        stop_ids = [
            cid
            for cid, chain in self.chains.items()
            if cid != self.default_chain_id
            and chain._consensus is not None
            and (cid not in chains or chains[cid].get("status") in ("stopping", "stopped", "error"))
        ]
        for cid in stop_ids:
            await self._stop_local_chain(cid)

        def mut(reg: dict[str, Any]) -> bool:
            dirty = False
            for _cid, entry in reg["chains"].items():
                if not isinstance(entry, dict):
                    continue
                owner = entry.get("owner_pid")
                if (
                    entry.get("status") in (ChainStatus.RUNNING.value, ChainStatus.STARTING.value)
                    and owner not in (None, my_pid)
                    and not _pid_alive(owner)
                ):
                    entry["status"] = ChainStatus.ERROR.value
                    entry["error_message"] = "owner process exited"
                    dirty = True
            for cid in stop_ids:
                entry = reg["chains"].get(cid)
                if entry is not None and entry.get("status") in ("stopping", "stopped"):
                    entry["status"] = ChainStatus.STOPPED.value
                    entry["stopped_at"] = time.time()
                    dirty = True
            return dirty

        self._registry_mutate(mut)
        self._sync_from_registry()

    async def registry_watch(self) -> None:
        """Periodic registry reconcile — the cross-worker control loop."""
        while True:
            await asyncio.sleep(self._registry_interval())
            try:
                await self._registry_reconcile()
            except asyncio.CancelledError:
                raise
            # a reconcile failure must not kill the watch loop
            except Exception as e:  # noqa: BLE001
                logger.error("Chain registry reconcile failed: %s", e)

    def get_chain_status(self, chain_id: str) -> ChainInstance | None:
        """Get status of a specific chain"""
        self._sync_from_registry()
        return self.chains.get(chain_id)

    def get_active_chains(self) -> list[ChainInstance]:
        """Get all active chain instances"""
        self._sync_from_registry()
        return [chain for chain in self.chains.values() if chain.status == ChainStatus.RUNNING]

    def get_all_chains(self) -> list[ChainInstance]:
        """Get all chain instances"""
        self._sync_from_registry()
        return list(self.chains.values())

    def _get_latest_block_height(self, chain_id: str) -> int:
        """Get the latest block height for a chain from the database"""
        with session_scope(chain_id) as session:
            block = session.exec(
                select(Block).where(Block.chain_id == chain_id).order_by(Block.height.desc()).limit(1)  # type: ignore[attr-defined]
            ).first()
            return block.height if block else 0

    def sync_chain(self, chain_id: str) -> bool:
        """
        Sync a specific chain to the highest block height among running chains.
        Uses gossip to broadcast sync status.
        """
        self._sync_from_registry()
        if chain_id not in self.chains:
            logger.warning("Chain %s does not exist", chain_id)
            return False
        chain = self.chains[chain_id]
        if chain.status != ChainStatus.RUNNING:
            logger.warning("Chain %s is not running", chain_id)
            return False
        try:
            chain_states: dict[str, int] = {}
            for cid, ch in self.chains.items():
                if ch.status == ChainStatus.RUNNING:
                    chain_states[cid] = self._get_latest_block_height(cid)
            if chain_states:
                max_block_chain = max(chain_states, key=lambda k: chain_states[k])
                target_block = chain_states[max_block_chain]
                if chain_id != max_block_chain:
                    logger.info(
                        "Chain %s at block %s, target %s (from %s) — full sync deferred to v0.6.4",
                        chain_id,
                        chain_states.get(chain_id, 0),
                        target_block,
                        max_block_chain,
                    )
            # Broadcast sync status via gossip
            local_height = chain_states.get(chain_id, 0)
            asyncio.ensure_future(gossip_broker.publish(f"chain.{chain_id}.sync", {"height": local_height}))
            logger.info("Sync completed for chain %s", chain_id)
            return True
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
            logger.error("Failed to sync chain %s: %s", chain_id, e)
            return False

    async def start(self) -> None:
        """Start multi-chain manager"""
        self.running = True
        logger.info("Starting multi-chain manager")
        tasks = [
            create_task_with_logging(self._chain_health_check(), name="multi_chain_health_check"),
            create_task_with_logging(self.registry_watch(), name="multi_chain_registry_watch"),
        ]
        try:
            await asyncio.gather(*tasks)
        except (OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
            logger.error("Multi-chain manager error: %s", e)
        finally:
            self.running = False

    async def start_secondary_chains(self) -> None:
        """Start secondary chains from island_chains config.

        The default chain is already initialized in __init__ and started
        by the main proposer logic. This method starts any additional
        chains listed in settings.island_chains (comma-separated).

        Failures are logged but do not prevent other chains from starting.
        """
        island_chains_str = getattr(settings, "island_chains", "")
        if not island_chains_str.strip():
            return
        self._sync_from_registry()
        chain_ids = [c.strip() for c in island_chains_str.split(",") if c.strip()]
        secondary = [c for c in chain_ids if c != self.default_chain_id and c not in self.chains]
        if not secondary:
            return
        logger.info("Starting %d secondary chain(s): %s", len(secondary), secondary)
        for chain_id in secondary:
            success = await self.start_chain(chain_id, chain_type=ChainType.MICRO)
            if not success:
                logger.error("Failed to start secondary chain %s (continuing with others)", chain_id)

    async def stop(self) -> None:
        """Stop multi-chain manager and all secondary chains."""
        self.running = False
        logger.info("Stopping multi-chain manager")
        # Stop only chains this process owns — remote workers' proposers are
        # theirs to stop (#4129). The default chain is managed by main.py.
        for chain_id in list(self.chains.keys()):
            if chain_id == self.default_chain_id:
                continue
            chain = self.chains[chain_id]
            if chain._consensus is not None and chain.status in (
                ChainStatus.RUNNING,
                ChainStatus.STARTING,
                ChainStatus.STOPPING,
            ):
                await self.stop_chain(chain_id)

    async def _chain_health_check(self) -> None:
        """Check health of chain instances"""
        health_interval = getattr(settings, "multi_chain_health_interval", 60)
        while self.running:
            try:
                self._sync_from_registry()
                for chain_id, chain in list(self.chains.items()):
                    if chain.status == ChainStatus.ERROR:
                        logger.warning("Chain %s in error state: %s", chain_id, chain.error_message)
                await asyncio.sleep(health_interval)
            except (OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
                logger.error("Chain health check error: %s", e)
                await asyncio.sleep(10)


multi_chain_manager_instance: MultiChainManager | None = None


def get_multi_chain_manager() -> MultiChainManager | None:
    """Get global multi-chain manager instance"""
    return multi_chain_manager_instance


def base_ports_from_env() -> tuple[int, int]:
    """Return the (rpc, p2p) base ports for the multi-chain manager.

    Reads the documented ``RPC_BIND_PORT``/``P2P_BIND_PORT`` names. The
    defaults match the live deployment: the RPC service binds 8202 and the
    p2p relay (``aitbc-blockchain-p2p`` wrapper) binds 7070 when
    ``P2P_BIND_PORT`` is unset.
    """
    return (
        int(os.getenv("RPC_BIND_PORT", "8202")),
        int(os.getenv("P2P_BIND_PORT", "7070")),
    )


def create_multi_chain_manager(
    default_chain_id: str,
    base_db_path: Path,
    base_rpc_port: int = 8202,
    base_p2p_port: int = 8200,
    port_allocator: PortAllocator | None = None,
) -> MultiChainManager:
    """Create and set global multi-chain manager instance"""
    global multi_chain_manager_instance
    multi_chain_manager_instance = MultiChainManager(
        default_chain_id, base_db_path, base_rpc_port, base_p2p_port, port_allocator=port_allocator
    )
    return multi_chain_manager_instance
