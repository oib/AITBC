"""#4198: registry flock must survive the atomic replace, and writers must
not share one temp name.

Pre-fix the flock was taken on ``multi-chain-registry.json`` itself — the
same file ``_store_registry`` then ``os.replace``d — so a second process
could open the NEW inode and take a second "exclusive" lock, and every
writer shared the fixed ``.tmp`` name. These pins cover: the lock file is
a stable never-replaced sidecar that stays locked across stores, and
three real processes reserving ports lose zero updates.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aitbc_chain.network.multi_chain_manager import MultiChainManager

SRC = Path(__file__).resolve().parents[1] / "src"


def _manager(tmp_path: Path) -> MultiChainManager:
    return MultiChainManager(
        "default",
        tmp_path / "chain.db",
        base_rpc_port=18202,
        base_p2p_port=18200,
    )


def _lock_path(mgr: MultiChainManager) -> Path:
    return mgr._registry_path().with_name("multi-chain-registry.lock")


def test_lock_file_is_stable_across_stores(tmp_path: Path):
    """The sidecar the flock lives on is never replaced by a store."""
    mgr = _manager(tmp_path)
    mgr._registry_update(lambda d: d["chains"].__setitem__("c1", {"status": "running"}))
    lock = _lock_path(mgr)
    assert lock.exists()
    ino_before = lock.stat().st_ino
    for i in range(3):
        mgr._registry_update(lambda d, i=i: d["chains"].__setitem__(f"c{i}", {}))
    assert lock.stat().st_ino == ino_before


def test_exclusive_lock_still_excludes_after_store(tmp_path: Path):
    """Holding the lock across a store must still block a second opener.

    Pre-fix this is exactly the lost-reservation window: the lock was on
    the data file's OLD inode, ``os.replace`` swapped in a new one, and a
    second ``LOCK_EX|LOCK_NB`` on the path succeeded immediately.
    """
    mgr = _manager(tmp_path)
    with mgr._registry_lock(True):
        mgr._store_registry(mgr._load_registry())
        fd = os.open(_lock_path(mgr), os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


def test_no_shared_tmp_file_left_behind(tmp_path: Path):
    mgr = _manager(tmp_path)
    mgr._registry_update(lambda d: d["chains"].__setitem__("c1", {}))
    leftovers = list(tmp_path.glob("multi-chain-registry.json*.tmp*"))
    assert leftovers == []


_WORKER = """
import json, sys
from pathlib import Path
sys.path.insert(0, {src!r})
from aitbc_chain.network.multi_chain_manager import MultiChainManager

mgr = MultiChainManager("default", Path({base!r}) / "chain.db",
                        base_rpc_port=18202, base_p2p_port=18200)
pairs = [list(mgr._allocate_ports("{worker}-" + str(i))) for i in range({count})]
print(json.dumps(pairs))
"""


@pytest.mark.parametrize("workers", [3])
def test_three_processes_lose_no_port_reservations(tmp_path: Path, workers: int):
    """Real subprocesses race on one registry — every reservation counts."""
    base = tmp_path / "data"
    base.mkdir()
    procs = []
    per_worker = 30
    for w in range(workers):
        script = _WORKER.format(src=str(SRC), base=str(base), worker=f"w{w}", count=per_worker)
        procs.append(
            subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
    all_pairs: list[tuple[int, int]] = []
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
        all_pairs.extend(tuple(pair) for pair in json.loads(out.strip().splitlines()[-1]))

    # Every issued pair unique — a lost update hands out the same ports twice.
    assert len(all_pairs) == workers * per_worker
    assert len(set(all_pairs)) == len(all_pairs)

    registry = json.loads((base / "multi-chain-registry.json").read_text())
    assert registry["next_rpc_port"] == 18202 + 1 + workers * per_worker
    assert registry["next_p2p_port"] == 18200 + 1 + workers * per_worker
