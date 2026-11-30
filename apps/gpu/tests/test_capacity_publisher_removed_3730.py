"""Pins for #3730: the dead capacity_publisher module stays deleted.

The module posted to the coordinator-api on :8203 (removed in the Oct-1
teardown), had no live caller, and raised an uncaught JSONDecodeError on
non-JSON 200 replies. The only reference was the miner worker's
best-effort hook, which is removed with it.
"""

from __future__ import annotations

from pathlib import Path

GPU_SRC = Path(__file__).resolve().parents[1] / "src"
MINER_WORKER = Path(__file__).resolve().parents[2] / "miner" / "src" / "miner_app" / "worker.py"


def test_gpu_app_package_dir_is_gone() -> None:
    assert not (GPU_SRC / "gpu_app").exists()


def test_capacity_publisher_source_is_gone() -> None:
    assert not list(GPU_SRC.rglob("capacity_publisher*.py"))


def test_no_test_imports_the_dead_module() -> None:
    tests_dir = Path(__file__).resolve().parent
    offenders = [
        p.name for p in tests_dir.glob("*.py") if "capacity_publisher" in p.read_text() and p.name != Path(__file__).name
    ]
    assert offenders == []


def test_miner_worker_has_no_capacity_publish_hook() -> None:
    src = MINER_WORKER.read_text()
    assert "capacity_publisher" not in src
    assert "publish_capacity" not in src
