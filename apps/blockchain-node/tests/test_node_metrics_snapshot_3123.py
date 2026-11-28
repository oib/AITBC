"""#3123: pid-unique tmp name in write_snapshot — concurrent writers cannot collide."""

from __future__ import annotations

import itertools
import os
import threading
import time
from pathlib import Path

import pytest

from aitbc_chain import node_metrics_snapshot as nms


@pytest.fixture
def snap(tmp_path: Path):
    path = tmp_path / "node_metrics.prom"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(nms, "snapshot_path", lambda: path)
        yield path


def test_tmp_name_carries_pid(snap: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The staged tmp is ``<target>.<pid>.tmp`` — two overlapping processes
    (restart) stage under different names, so one's ``os.replace`` can never
    consume the other's tmp."""
    names: list[str] = []
    real_replace = os.replace

    def spy_replace(src: object, dst: object) -> None:
        names.append(Path(src).name)  # type: ignore[arg-type]
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy_replace)
    nms.write_snapshot(snap)
    assert names == [f"{snap.name}.{os.getpid()}.tmp"]


def test_concurrent_writers_do_not_collide(snap: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two writers with distinct pids racing write_snapshot: every write
    lands, no FileNotFoundError, and the target holds a complete snapshot."""
    pids = itertools.count(400_000)
    monkeypatch.setattr(os, "getpid", lambda: next(pids))
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for _ in range(25):
                nms.write_snapshot(snap)
        except OSError as exc:  # the #3123 failure mode
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    first = snap.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith(nms._PID_PREFIX)
    assert not list(snap.parent.glob(f"{snap.name}.*.tmp"))


def test_stale_tmps_are_swept_fresh_ones_kept(snap: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer that died between write and replace leaves ``<name>.<pid>.tmp``;
    the next write removes tmps older than the staleness bound but leaves a
    fresh tmp alone (a live concurrent writer)."""
    monkeypatch.setattr(nms.settings, "node_metrics_snapshot_interval_seconds", 5.0)
    stale = snap.parent / f"{snap.name}.999999.tmp"
    fresh = snap.parent / f"{snap.name}.888888.tmp"
    stale.write_text("partial", encoding="utf-8")
    fresh.write_text("partial", encoding="utf-8")
    old = time.time() - 3600
    os.utime(stale, (old, old))

    nms.write_snapshot(snap)

    assert not stale.exists()
    assert fresh.exists()
    fresh.unlink()
