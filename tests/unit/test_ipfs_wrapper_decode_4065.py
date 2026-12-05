"""AUDIT-IP-UNDECODABLE-LINE-STALLS-FORWARDING-1 (#4065).

Both IPFS wrappers ran ``ipfs daemon`` with ``universal_newlines=True`` and no
``errors=`` override, so the pipe decoded as strict UTF-8. One undecodable byte
raised ``UnicodeDecodeError`` inside the forwarding loop; the exception stayed
pending through ``finally: proc.wait()`` while the child kept writing into a
pipe nobody read — the daemon stalled once the 64 KiB buffer filled and its log
output was lost from that point on.

These tests run each wrapper as a real script against a fake ``ipfs`` binary
that emits invalid UTF-8 between valid lines, and assert the wrapper exits
cleanly and forwards the lines on both sides of the bad byte.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path


APPS_IPFS = Path(__file__).resolve().parents[2] / "apps/ipfs"

# A fake Kubo: `init` leaves a minimal config for the island daemon's direct
# JSON rewrite; `daemon` prints valid lines around one invalid-UTF-8 burst and
# exits 0 — exactly what the auditor's repro did.
FAKE_IPFS = """#!/usr/bin/env python3
import os
import sys
import time

if len(sys.argv) > 1 and sys.argv[1] == "init":
    repo = os.environ["IPFS_PATH"]
    with open(os.path.join(repo, "config"), "w") as fh:
        fh.write("{}")
    sys.exit(0)

out = sys.stdout.buffer
out.write(b"kubo line before bad byte\\n")
out.write(b"invalid \\xff\\xfe utf8 \\xc3\\x28 bytes\\n")
out.write(b"kubo line after bad byte\\n")
out.flush()
time.sleep(0.2)
sys.exit(0)
"""


def _fake_ipfs(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-ipfs"
    fake.write_text(FAKE_IPFS)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def _wrapper_env(tmp_path: Path, fake: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LOG_DIR": str(tmp_path / "logs"),
        "IPFS_BIN": str(fake),
        "PYTHONUNBUFFERED": "1",
    }
    return env


def _log_text(tmp_path: Path, service: str) -> str:
    logs = tmp_path / "logs" / service
    if not logs.is_dir():
        return ""
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in logs.glob("*.log"))


def _run_wrapper(
    script: Path, args: list[str], env: dict[str, str], timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_public_daemon_forwards_past_undecodable_bytes(tmp_path: Path) -> None:
    fake = _fake_ipfs(tmp_path)
    proc = _run_wrapper(APPS_IPFS / "ipfs-daemon.py", [], _wrapper_env(tmp_path, fake))

    assert proc.returncode == 0, f"wrapper died: rc={proc.returncode}\nstderr={proc.stderr[-2000:]}"
    log = _log_text(tmp_path, "ipfs")
    assert "kubo line before bad byte" in log
    assert "kubo line after bad byte" in log


def test_island_daemon_forwards_past_undecodable_bytes(tmp_path: Path) -> None:
    fake = _fake_ipfs(tmp_path)
    data_dir = tmp_path / "data"
    island_id = "isl-4065"
    repo = data_dir / "ipfs-island" / island_id
    env = _wrapper_env(tmp_path, fake)
    env["AITBC_DATA_DIR"] = str(data_dir)

    proc = _run_wrapper(
        APPS_IPFS / "island_ipfs_daemon.py",
        ["--island-id", island_id, "--repo", str(repo), "--hub"],
        env,
    )

    assert proc.returncode == 0, f"wrapper died: rc={proc.returncode}\nstderr={proc.stderr[-2000:]}"
    log = _log_text(tmp_path, "island-ipfs")
    assert "kubo line before bad byte" in log
    assert "kubo line after bad byte" in log
