"""#4513: link-systemd.sh must purge ghost unit skeletons pinned by references.

systemd keeps an inactive not-found skeleton for any unit name referenced in a
live unit file's dependency lines. Removing the unit file/link never completes
teardown while sibling deployed unit files still name it. The purge sweep in
link-systemd.sh scrubs those references from plain deployed copies (symlinked
files converge via the repo-side invariant) and reloads.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "utils" / "link-systemd.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

GHOST = "aitbc-coordinator-api.service"

SYSTEMCTL_STUB = """#!/bin/bash
# first arg is the subcommand
if [ "$1" = "list-units" ]; then
    # report the ghost only while its reference still exists in the scrub file
    if grep -q "GHOSTNAME" "$AITBC_SYSTEMD_DIR/aitbc-island-ipfs.service" 2>/dev/null; then
        echo "GHOSTNAME loaded inactive not-found ghost"
    fi
    exit 0
fi
if [ "$1" = "show" ]; then
    echo "not-found"
    exit 0
fi
exit 0
"""


@pytest.fixture
def sandbox(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "systemctl"
    stub.write_text(SYSTEMCTL_STUB.replace("GHOSTNAME", GHOST))
    stub.chmod(0o755)

    sysdir = tmp_path / "systemd"
    etcdir = tmp_path / "etc"
    tmpfiles = tmp_path / "tmpfiles.d"
    for d in (sysdir, etcdir, tmpfiles):
        d.mkdir()

    carrier = sysdir / "aitbc-island-ipfs.service"
    carrier.write_text(f"[Unit]\nAfter=network.target {GHOST}\nWants={GHOST}\n\n[Service]\nExecStart=/bin/true\n")
    symlinked = sysdir / "aitbc-blockchain-node.service"
    symlink_target = tmp_path / "repo-copy.service"
    symlink_target.write_text(f"[Unit]\nAfter={GHOST}\n")
    symlinked.symlink_to(symlink_target)

    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "AITBC_SYSTEMD_DIR": str(sysdir),
        "AITBC_ETC_DIR": str(etcdir),
        "AITBC_TMPFILES_DIR": str(tmpfiles),
        "AITBC_SYSTEMCTL_STUB_DIR": str(sysdir),
    }
    return {"sysdir": sysdir, "carrier": carrier, "symlink_target": symlink_target, "env": env}


def _run(sandbox: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=sandbox["env"], timeout=120)


def test_purge_scrubs_ghost_references_from_plain_copies(sandbox: dict) -> None:
    result = _run(sandbox)
    content = sandbox["carrier"].read_text()
    assert GHOST not in content, f"ghost reference survived the purge:\n{content}"
    assert "network.target" in content, "unrelated tokens must be preserved"
    assert "Scrubbed reference" in result.stdout
    assert f"Purged: {GHOST}" in result.stdout


def test_purge_drops_empty_dependency_directives(sandbox: dict) -> None:
    _run(sandbox)
    content = sandbox["carrier"].read_text()
    assert not any(line.rstrip() in ("Wants=", "After=") for line in content.splitlines()), content


def test_purge_never_edits_symlinked_unit_files(sandbox: dict) -> None:
    _run(sandbox)
    assert GHOST in sandbox["symlink_target"].read_text(), (
        "symlinked files must converge via the repo, never be edited in place"
    )


def test_purge_preserves_other_unit_references(sandbox: dict) -> None:
    other = sandbox["sysdir"] / "aitbc-other.service"
    other.write_text("[Unit]\nAfter=network.target aitbc-blockchain-node.service\n")
    _run(sandbox)
    assert "aitbc-blockchain-node.service" in other.read_text()
