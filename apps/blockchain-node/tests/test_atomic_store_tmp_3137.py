"""#3137: consensus/contract stores stage writes under ``<name>.<pid>.tmp``.

Restart overlap runs two node processes against the same data dir; the
shared ``<name>.tmp`` staging file let one's ``os.replace`` consume the
other's tmp mid-write — the #3123 node_metrics_snapshot ENOENT class.
``aitbc_chain.atomic_file.atomic_write_text`` is the shared fix; these
pins cover the helper and prove every cited store routes through it.
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from pathlib import Path

import pytest

from aitbc_chain import atomic_file
from aitbc_chain.atomic_file import atomic_write_text
from aitbc_chain.consensus.vote_journal import VoteJournal

_REPO_SRC = Path(__file__).resolve().parents[1] / "src" / "aitbc_chain"
_CITED_STORES = [
    "consensus/vote_journal.py",
    "consensus/remote_attestation_evidence.py",
    "consensus/remote_attestation_round_lock.py",
    "consensus/pbft_safety_store.py",
    "consensus/abandon.py",
    "contracts/dispute_resolution.py",
    "network/island_manager.py",
]


def test_tmp_name_carries_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The staged tmp is ``<name>.<pid>.tmp`` — two overlapping processes
    (restart) stage under different names."""
    target = tmp_path / "store.json"
    names: list[str] = []
    real_replace = os.replace

    def spy_replace(src: object, dst: object) -> None:
        names.append(Path(src).name)  # type: ignore[arg-type]
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy_replace)
    atomic_write_text(target, '{"v": 1}')
    assert names == [f"{target.name}.{os.getpid()}.tmp"]
    assert target.read_text() == '{"v": 1}'
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_writers_do_not_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two writers with distinct pids racing atomic_write_text: every write
    lands, no FileNotFoundError, target holds a complete payload."""
    target = tmp_path / "store.json"
    pids = itertools.count(400_000)
    monkeypatch.setattr(os, "getpid", lambda: next(pids))
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(25):
                atomic_write_text(target, f'{{"w": {i}}}')
        except OSError as exc:  # the #3137 failure mode
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert target.read_text().startswith('{"w":')
    assert not list(tmp_path.glob("*.tmp"))


def test_stale_tmps_swept_fresh_and_live_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer that died mid-write leaves ``<name>.<pid>.tmp`` (and legacy
    ``<name>.tmp``); the next write removes tmps older than the bound but
    leaves a fresh tmp alone."""
    target = tmp_path / "store.json"
    monkeypatch.setattr(atomic_file, "_STALE_TMP_SECONDS", 60.0)
    stale_pid = tmp_path / "store.json.999999.tmp"
    stale_legacy = tmp_path / "store.json.tmp"
    fresh = tmp_path / "store.json.888888.tmp"
    for p in (stale_pid, stale_legacy, fresh):
        p.write_text("partial")
    old = time.time() - 3600
    for p in (stale_pid, stale_legacy):
        os.utime(p, (old, old))

    atomic_write_text(target, "{}")

    assert not stale_pid.exists()
    assert not stale_legacy.exists()
    assert fresh.exists()
    fresh.unlink()


def test_fsync_flag_still_writes(tmp_path: Path) -> None:
    target = tmp_path / "journal.json"
    atomic_write_text(target, '{"votes": []}', fsync=True)
    assert target.read_text() == '{"votes": []}'


def test_vote_journal_persist_uses_pid_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real store's persist path stages under ``<name>.<pid>.tmp`` —
    unfixed it staged under the shared ``<name>.tmp``."""
    target = tmp_path / "vote_journal.json"
    journal = VoteJournal("ait-test-3137", path=target)
    names: list[str] = []
    real_replace = os.replace

    def spy_replace(src: object, dst: object) -> None:
        names.append(Path(src).name)  # type: ignore[arg-type]
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy_replace)
    journal._persist()

    assert names == [f"{target.name}.{os.getpid()}.tmp"]
    assert target.exists()


@pytest.mark.parametrize("rel", _CITED_STORES)
def test_cited_store_has_no_shared_tmp_staging(rel: str) -> None:
    """Every store the audit cited must route through atomic_write_text —
    no ``<name> + ".tmp"`` staging may remain."""
    src = (_REPO_SRC / rel).read_text(encoding="utf-8")
    assert 'name + ".tmp"' not in src, f"{rel} still stages through a shared .tmp"
    assert "atomic_write_text" in src, f"{rel} does not use the shared atomic writer"
