"""AUDIT-IP-GOLOG-ENV-SCRUBBED-1 (#4066).

``subprocess_env``'s allowlist dropped every ``GOLOG_*`` variable, so the
plain unit's ``GOLOG_LOG_LEVEL=info`` / ``GOLOG_LOG_FMT=nocolor`` never
reached Kubo and an operator could not tune the island daemon's log level
from its env file. Both wrappers now pass the ``GOLOG_`` prefix through.

This runs ``ipfs-daemon.py`` as a real script against a fake ``ipfs`` that
dumps its environment, and asserts the GOLOG vars arrive while unrelated
service vars stay scrubbed.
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


def test_plain_wrapper_passes_golog_env_to_kubo(tmp_path: Path) -> None:
    dump = tmp_path / "child-env.json"
    fake = tmp_path / "fake-ipfs"
    fake.write_text(
        f"#!/usr/bin/env python3\nimport json, os\nwith open({str(dump)!r}, 'w') as fh:\n    json.dump(dict(os.environ), fh)\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LOG_DIR": str(tmp_path / "logs"),
        "IPFS_BIN": str(fake),
        "IPFS_PATH": "/tmp/ipfs-test-path",
        "GOLOG_LOG_LEVEL": "debug",
        "GOLOG_LOG_FMT": "nocolor",
        "AITBC_TEST_SECRET": "hunter2",
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.run(
        [sys.executable, str(APPS_IPFS / "ipfs-daemon.py")],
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
    assert child_env.get("IPFS_PATH") == "/tmp/ipfs-test-path"
    assert "AITBC_TEST_SECRET" not in child_env
