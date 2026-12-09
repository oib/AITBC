"""#4510 / PERF-RPC-WORKER-TOPOLOGY-1: run-rpc.sh topology control.

Single-process is the default — no `--workers` flag reaches uvicorn unless
RPC_WORKERS is explicitly set — because every process pays the ~98 MiB app
import floor plus private heap, and the fleet's measured rpc concurrency is
far inside one async worker's capacity. The escape hatch must survive
verbatim for hosts that genuinely need the multi-worker model.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "apps/blockchain-node/scripts/run-rpc.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def recording_python(tmp_path: Path) -> tuple[Path, Path]:
    """Stub python that records argv instead of execing uvicorn."""
    out = tmp_path / "argv.txt"
    stub = tmp_path / "pystub"
    stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > {out}\n')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub, out


def _run(stub: Path, env_extra: dict[str, str]) -> list[str]:
    import os

    env = os.environ.copy()
    env.update(env_extra)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert result.returncode == 0, f"runner failed: {result.stderr}"
    argv_file = env_extra["ARGV_OUT"]
    return Path(argv_file).read_text().splitlines()


def _env(stub: Path, tmp_path: Path, **extra: str) -> dict[str, str]:
    out = tmp_path / "argv.txt"

    # point the stub at its own output file
    stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > {out}\n')
    base = {
        "AITBC_RPC_PYTHON": str(stub),
        "RPC_BIND_HOST": "127.0.0.1",
        "RPC_BIND_PORT": "8202",
        "ARGV_OUT": str(out),
    }
    base.update(extra)
    return base


def test_default_is_single_process(recording_python: tuple[Path, Path], tmp_path: Path) -> None:
    stub, _ = recording_python
    argv = _run(stub, _env(stub, tmp_path))
    assert "--workers" not in argv, "default must not spawn workers"
    assert "-m" in argv and "uvicorn" in argv


def test_workers_escape_hatch_passthrough(recording_python: tuple[Path, Path], tmp_path: Path) -> None:
    stub, _ = recording_python
    argv = _run(stub, _env(stub, tmp_path, RPC_WORKERS="3"))
    assert "--workers" in argv
    assert argv[argv.index("--workers") + 1] == "3"


def test_empty_workers_is_single_process(recording_python: tuple[Path, Path], tmp_path: Path) -> None:
    stub, _ = recording_python
    argv = _run(stub, _env(stub, tmp_path, RPC_WORKERS=""))
    assert "--workers" not in argv


def test_bind_host_port_passthrough(recording_python: tuple[Path, Path], tmp_path: Path) -> None:
    stub, _ = recording_python
    argv = _run(stub, _env(stub, tmp_path))
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert argv[argv.index("--port") + 1] == "8202"


def test_units_use_the_runner() -> None:
    for unit in ("aitbc-blockchain-rpc.service", "aitbc-blockchain-rpc-island.service"):
        src = (REPO_ROOT / "apps/blockchain-node" / unit).read_text()
        assert "ExecStart=/opt/aitbc/apps/blockchain-node/scripts/run-rpc.sh" in src
        assert "--workers 2" not in src, f"{unit} still hardcodes the multi-worker layout"
