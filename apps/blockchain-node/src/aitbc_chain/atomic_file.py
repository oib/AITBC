"""Pid-unique tmp + ``os.replace`` atomic file writes (#3137).

During a restart the old and new node processes overlap against the same
data dir. Stores that stage through a shared ``<name>.tmp`` let one's
``os.replace`` consume the other's tmp mid-write — the #3123
node_metrics_snapshot ENOENT class, now closed for every consensus and
contract store that persists JSON state.

``atomic_write_text`` stages under ``<name>.<pid>.tmp`` so concurrent
writers never share a staging file, sweeps tmps left behind by writers
that died mid-write, and always unlinks its own tmp. Callers that need a
stronger durability story (vote journals, safety stores) pass
``fsync=True``; the directory fsync some stores need afterwards stays
site-local.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

# A live writer holds its tmp for milliseconds; anything older than this
# belongs to a dead writer. Generous on purpose — these stores write on
# consensus events, not per-second, so a slow fs must not lose a tmp a
# still-running writer is about to replace.
_STALE_TMP_SECONDS = 3600.0


def _sweep_stale_tmps(target: Path, stale_seconds: float) -> None:
    """Remove ``<name>.*.tmp`` (and legacy ``<name>.tmp``) older than the bound."""
    cutoff = time.time() - stale_seconds
    patterns = (f"{target.name}.*.tmp", f"{target.name}.tmp")
    for pattern in patterns:
        try:
            candidates = list(target.parent.glob(pattern))
        except OSError:
            continue
        for stale in candidates:
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except OSError:
                pass


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = False,
    stale_seconds: float = _STALE_TMP_SECONDS,
) -> None:
    """Write ``text`` to ``path`` atomically: pid-unique tmp, replace, cleanup.

    Raises ``OSError`` on failure exactly like the ``open``/``os.replace``
    sequence it replaces; the tmp is always unlinked afterwards.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _sweep_stale_tmps(path, stale_seconds)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding=encoding) as fh:
            fh.write(text)
            if fsync:
                fh.flush()
                os.fsync(fh.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
