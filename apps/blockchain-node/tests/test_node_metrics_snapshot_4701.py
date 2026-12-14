"""#4701: chain-scoped snapshot path — node + island chains sharing one
DATA_DIR must not overwrite each other's node_metrics snapshot (the
collision that flapped rpc /metrics process="node" series and
false-fired SyncReorgCompleted)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aitbc_chain import node_metrics_snapshot as nms


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(nms, "DATA_DIR", tmp_path)
    return tmp_path


def _foreign_snapshot(path: Path, body: str, pid: int = 424242) -> None:
    path.write_text(f"{nms._PID_PREFIX}{pid} ts={time.time():.0f}\n{body}", encoding="utf-8")


def test_snapshot_path_is_chain_scoped(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nms.settings, "chain_id", "bc-2")
    assert nms.snapshot_path() == data_dir / "node_metrics.bc-2.prom"
    monkeypatch.setattr(nms.settings, "chain_id", "bc-2-island-1")
    assert nms.snapshot_path() == data_dir / "node_metrics.bc-2-island-1.prom"


def test_snapshot_path_sanitizes_chain_id(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nms.settings, "chain_id", "bc/2:odd id")
    name = nms.snapshot_path().name
    assert "/" not in name and ":" not in name and " " not in name
    assert name.startswith("node_metrics.") and name.endswith(".prom")


def test_snapshot_path_empty_chain_id_keeps_legacy_name(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nms.settings, "chain_id", "")
    assert nms.snapshot_path() == data_dir / "node_metrics.prom"
    assert nms._snapshot_targets() == [data_dir / "node_metrics.prom"]


def test_two_chains_same_data_dir_do_not_clobber(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The #4701 regression: island's snapshot must be invisible to the
    main chain's RPC reader (and vice versa)."""
    monkeypatch.setattr(nms.settings, "chain_id", "bc-2-island-1")
    island_path = nms.snapshot_path()
    _foreign_snapshot(island_path, "sync_reorgs_total 0.0\n")

    monkeypatch.setattr(nms.settings, "chain_id", "bc-2")
    assert nms.read_snapshot() == ""  # main chain's own file is absent

    monkeypatch.setattr(nms.settings, "chain_id", "bc-2-island-1")
    assert "sync_reorgs_total 0.0" in nms.read_snapshot()


def test_snapshot_targets_include_legacy_mirror(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nms.settings, "chain_id", "bc-2")
    targets = nms._snapshot_targets()
    assert targets == [data_dir / "node_metrics.bc-2.prom", data_dir / "node_metrics.prom"]
