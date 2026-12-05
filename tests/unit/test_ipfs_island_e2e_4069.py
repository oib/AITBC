"""#4069: end-to-end island wrapper run against a fake ``ipfs`` binary.

The unit tests cover the pieces; this drives ``island_ipfs_daemon.py`` as
a real script and asserts the whole provisioning path: ``ipfs init`` runs
before ``daemon``, the hub-minted swarm.key lands mode-600, and the
config rewrite applies ports, announce, bootstrap and AutoConf-off.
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
import os, sys

calls = os.environ["IPFS_FAKE_CALLS"]
with open(calls, "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")

if len(sys.argv) > 1 and sys.argv[1] == "init":
    repo = os.environ["IPFS_PATH"]
    os.makedirs(repo, exist_ok=True)
    with open(os.path.join(repo, "config"), "w") as fh:
        fh.write("{}")
    sys.exit(0)

sys.exit(0)
"""


def test_island_wrapper_provisions_repo_against_fake_ipfs(tmp_path: Path) -> None:
    calls = tmp_path / "ipfs-calls.log"
    fake = tmp_path / "fake-ipfs"
    fake.write_text(FAKE_IPFS)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    data_dir = tmp_path / "data"
    island_id = "isl-4069"
    repo = data_dir / "ipfs-island" / island_id

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LOG_DIR": str(tmp_path / "logs"),
        "IPFS_BIN": str(fake),
        "AITBC_DATA_DIR": str(data_dir),
        "IPFS_FAKE_CALLS": str(calls),
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(APPS_IPFS / "island_ipfs_daemon.py"),
            "--island-id",
            island_id,
            "--hub",
            "--api-port",
            "15002",
            "--gateway-port",
            "18081",
            "--swarm-port",
            "14002",
            "--bootstrap",
            "/ip4/10.0.0.9/tcp/4001",
            "--announce",
            "/ip4/203.0.113.5/tcp/14002",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(REPO_ROOT),
    )

    assert proc.returncode == 0, f"wrapper died: rc={proc.returncode}\nstderr={proc.stderr[-2000:]}"

    # init ran before daemon, against the island repo
    log = calls.read_text().splitlines()
    assert log[0].startswith("init"), log
    assert any(line.startswith("daemon") for line in log), log

    # hub minted a real swarm key, mode 600
    key = (repo / "swarm.key").read_text()
    assert "/key/swarm/psk/1.0.0/" in key
    assert (repo / "swarm.key").stat().st_mode & 0o777 == 0o600

    # config rewrite applied ports, announce, bootstrap, AutoConf off
    config = json.loads((repo / "config").read_text())
    assert config["Addresses"]["API"] == "/ip4/127.0.0.1/tcp/15002"
    assert config["Addresses"]["Gateway"] == "/ip4/127.0.0.1/tcp/18081"
    assert config["Addresses"]["Swarm"][0] == "/ip4/0.0.0.0/tcp/14002"
    assert config["Addresses"]["Announce"] == ["/ip4/203.0.113.5/tcp/14002"]
    assert config["Bootstrap"] == ["/ip4/10.0.0.9/tcp/4001"]
    assert config["AutoConf"]["Enabled"] is False
