"""Node-process metrics registry snapshot, readable through the RPC ``/metrics``.

The node (consensus/sync) and the RPC server are separate processes, each with
its own in-memory ``metrics_registry``. Consensus counters such as
``pbft_intake_drop_*`` or ``pbft_view_change_*`` are incremented in the node
process, so the RPC ``/metrics`` route never showed them (drill2 #2205: counters
"unreadable" for exactly this reason). The node writes its rendered registry to
a small file every few seconds; the RPC route appends it to its own output. No
new port or listener; the reading is at most one interval stale.

A snapshot written by the same process is skipped on read (single-process
deployments already render the registry directly — appending it again would
duplicate every series).

Both processes import ``aitbc_chain.metrics`` and register the same names,
so a naive append exposes shared families twice — duplicate samples AND
duplicate ``# TYPE`` lines, which strict parsers reject and Prometheus
counts as dropped duplicates (#2488). ``with_node_snapshot`` therefore
merges by *series*, not by name (#2504): every snapshot sample is tagged
``process="node"`` so the node process's value survives next to the RPC
process's own same-named series, and the snapshot's ``# TYPE``/``# HELP``
lines for families the RPC render already declares are dropped — one
declaration per family, no duplicate samples.

The snapshot file is scoped by ``settings.chain_id`` (#4701): hosts run
several chains as separate ``aitbc_chain.main`` processes sharing one
``DATA_DIR`` (e.g. bc-2 plus a bc-2-island-1 companion), and an unscoped
``node_metrics.prom`` let them overwrite each other every interval — the
RPC ``/metrics`` ``process="node"`` series then flapped between chains'
values and ``increase()``-based alerts (SyncReorgCompleted et al.)
false-fired. A process with no ``chain_id`` keeps the legacy filename.
The writer still mirrors to the legacy path so a not-yet-updated RPC
keeps serving node metrics during a rolling deploy.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path

from aitbc.constants import DATA_DIR

from .config import settings
from .logger import get_logger
from .metrics import metrics_registry

logger = get_logger(__name__)

# A snapshot older than this many intervals is considered dead and not served.
_STALE_INTERVALS = 6.0
_PID_PREFIX = "# aitbc-node-metrics-snapshot pid="


def _chain_tag() -> str:
    """Filename-safe tag for this process's chain, or ``""`` when unset."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", (settings.chain_id or "").strip())


def snapshot_path() -> Path:
    tag = _chain_tag()
    name = f"node_metrics.{tag}.prom" if tag else "node_metrics.prom"
    return Path(DATA_DIR) / name


def _legacy_snapshot_path() -> Path:
    return Path(DATA_DIR) / "node_metrics.prom"


def _snapshot_targets() -> list[Path]:
    """Files the snapshot loop refreshes: the chain-scoped path, plus the
    legacy unscoped path when it differs so pre-#4701 RPC readers keep
    working through a rolling deploy."""
    target = snapshot_path()
    legacy = _legacy_snapshot_path()
    return [target] if legacy == target else [target, legacy]


def _sweep_stale_tmps(target: Path) -> None:
    """Remove pid-unique tmps left behind by writers that died mid-write (#3123).

    Only files older than the snapshot staleness bound are touched, so a
    concurrent live writer's fresh tmp is never removed.
    """
    try:
        interval = float(getattr(settings, "node_metrics_snapshot_interval_seconds", 5.0))
        cutoff = time.time() - interval * _STALE_INTERVALS
        for stale in target.parent.glob(f"{target.name}.*.tmp"):
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _write_one(target: Path, body: str) -> None:
    _sweep_stale_tmps(target)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_snapshot(path: Path | None = None) -> None:
    """Atomically write this process's rendered registry.

    The tmp name carries the pid (#3123): during a restart the old and
    new node processes overlap, and a shared ``*.tmp`` name let one's
    ``os.replace`` consume the other's tmp mid-write.

    Writes exactly ``path`` (or ``snapshot_path()``). The legacy-mirror
    write lives in ``snapshot_loop`` so direct ``write_snapshot(path)``
    callers — tests included — never touch the shared legacy file.
    """
    target = path or snapshot_path()
    body = f"{_PID_PREFIX}{os.getpid()} ts={time.time():.0f}\n{metrics_registry.render_prometheus()}"
    _write_one(target, body)


def read_snapshot(path: Path | None = None, max_age: float | None = None) -> str:
    """The node process's snapshot text, or ``""`` (missing, stale, own pid)."""
    target = path or snapshot_path()
    interval = float(getattr(settings, "node_metrics_snapshot_interval_seconds", 5.0))
    limit = max_age if max_age is not None else interval * _STALE_INTERVALS
    try:
        if time.time() - target.stat().st_mtime > limit:
            return ""
        text = target.read_text(encoding="utf-8")
    except OSError:
        return ""
    first, _, rest = text.partition("\n")
    if not first.startswith(_PID_PREFIX):
        return ""
    pid = first[len(_PID_PREFIX) :].split(" ", 1)[0]
    if pid == str(os.getpid()):
        return ""
    return rest


def _exposition_names(rendered: bytes) -> set[str]:
    """Metric names in an exposition: TYPE/HELP subjects plus sample names.

    Sample names matter for summaries — ``foo`` renders ``foo_count`` /
    ``foo_sum`` samples under one ``# TYPE foo summary`` line, and the
    snapshot's copies of those samples must dedup against the RPC render's
    sample names, not just its TYPE subjects.
    """
    names: set[str] = set()
    for raw in rendered.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            parts = line.split()
            if len(parts) >= 3 and parts[1] in ("TYPE", "HELP"):
                names.add(parts[2])
            continue
        names.add(line.split("{", 1)[0].split()[0])
    return names


def _tag_node_sample(line: str) -> str:
    """Add ``process="node"`` to a sample's label set.

    The snapshot is the *node* process's registry; tagging every sample
    keeps it a distinct series from the RPC process's same-named one
    instead of colliding with it (#2504). A sample already carrying a
    ``process`` label is left alone.
    """
    stripped = line.strip()
    if re.search(r'[{,]process="', stripped):
        return line
    head, sep, tail = stripped.partition("{")
    if sep:
        return f'{head}{{process="node",{tail}'
    name, _, rest = stripped.partition(" ")
    return f'{name}{{process="node"}} {rest}'


def _merge_node_snapshot(node_metrics: str, known: set[str]) -> str:
    """Snapshot text safe to append to the RPC render.

    ``# TYPE``/``# HELP`` lines for families ``known`` already declares are
    dropped (one declaration per family); every sample is tagged
    ``process="node"`` so shared names keep BOTH processes' values as
    distinct series — dedup by series, not by name (#2504). Node-only
    families pass through with their declarations intact.
    """
    kept: list[str] = []
    for line in node_metrics.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            parts = stripped.split()
            if len(parts) >= 3 and parts[1] in ("TYPE", "HELP") and parts[2] in known:
                continue
            kept.append(line)
            continue
        kept.append(_tag_node_sample(line))
    return "\n".join(kept) + ("\n" if kept else "")


def with_node_snapshot(rendered: bytes) -> bytes:
    """``rendered`` plus the node-process snapshot when enabled and fresh."""
    if not getattr(settings, "node_metrics_snapshot_enabled", True):
        return rendered
    node_metrics = read_snapshot()
    if not node_metrics.strip():
        return rendered
    filtered = _merge_node_snapshot(node_metrics, _exposition_names(rendered))
    if not filtered.strip():
        return rendered
    return rendered + b"\n# node-process registry (snapshot)\n" + filtered.encode()


async def snapshot_loop() -> None:
    """Node-process task: refresh the snapshot until cancelled. Never raises."""
    interval = max(1.0, float(getattr(settings, "node_metrics_snapshot_interval_seconds", 5.0)))
    while True:
        try:
            for target in _snapshot_targets():
                await asyncio.to_thread(write_snapshot, target)
        except OSError as exc:
            logger.warning("node metrics snapshot write failed: %s", exc)
        await asyncio.sleep(interval)
