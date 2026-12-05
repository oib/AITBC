"""AUDIT-IP-GOLOG-ENV-SCRUBBED-1 (#4066).

``subprocess_env``'s allowlist dropped every ``GOLOG_*`` variable, so the
unit's ``GOLOG_LOG_LEVEL``/``GOLOG_LOG_FMT`` never reached Kubo and an
operator could not tune the island daemon's log level from its env file.
The wrapper now passes the ``GOLOG_`` prefix through.

This runs ``island_ipfs_daemon.py`` (the only IPFS wrapper since the
plain ``ipfs-daemon.py`` was retired in #4068) as a real script against a
fake ``ipfs`` that dumps its environment, and asserts the GOLOG vars
arrive while unrelated service vars stay scrubbed.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

APPS_IPFS = Path(__file__).resolve().parents[2] / "apps/ipfs"
REPO_ROOT = APPS_IPFS.parents[1]

FAKE_IPFS = """#!/usr/bin/env python3
import json, os, sys

if len(sys.argv) > 1 and sys.argv[1] == "init":
    repo = os.environ["IPFS_PATH"]
    os.makedirs(repo, exist_ok=True)
    with open(os.path.join(repo, "config"), "w") as fh:
        fh.write("{}")
    sys.exit(0)

with open(__DUMP__, "w") as fh:
    json.dump(dict(os.environ), fh)
sys.exit(0)
"""


def test_island_wrapper_passes_golog_env_to_kubo(tmp_path: Path) -> None:
    dump = tmp_path / "child-env.json"
    fake = tmp_path / "fake-ipfs"
    fake.write_text(FAKE_IPFS.replace("__DUMP__", repr(str(dump))))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    data_dir = tmp_path / "data"
    island_id = "isl-4066"
    repo = data_dir / "ipfs-island" / island_id

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LOG_DIR": str(tmp_path / "logs"),
        "IPFS_BIN": str(fake),
        "AITBC_DATA_DIR": str(data_dir),
        "GOLOG_LOG_LEVEL": "debug",
        "GOLOG_LOG_FMT": "nocolor",
        "AITBC_TEST_SECRET": "hunter2",
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.run(
        [sys.executable, str(APPS_IPFS / "island_ipfs_daemon.py"), "--island-id", island_id, "--hub"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(REPO_ROOT),
    )

    assert proc.returncode == 0, f"wrapper died: rc={proc.returncode}\nstderr={proc.stderr[-1000:]}"
    child_env = json.loads(dump.read_text())
    assert child_env.get("GOLOG_LOG_LEVEL") == "debug"
    assert child_env.get("GOLOG_LOG_FMT") == "nocolor"
    assert child_env.get("IPFS_PATH") == str(repo)
    assert "AITBC_TEST_SECRET" not in child_env
