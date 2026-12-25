"""#5303 pins — cross-host product checkout HEAD parity."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "monitoring" / "check-fleet-checkout-parity.sh"

SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture()
def fleet(tmp_path):
    hosts: dict[str, str] = {}
    stub = tmp_path / "ssh-stub"
    hosts_file = tmp_path / "hosts"

    def write_stub() -> None:
        stub.write_text(
            "#!/bin/bash\n"
            'host=""\n'
            'for a in "$@"; do\n'
            '  case "$a" in\n'
            "    -o) shift 2>/dev/null; ;;\n"
            "    BatchMode=yes|ConnectTimeout=10) ;;\n"
            "    -*) ;;\n"
            '    *) if [ -z "$host" ]; then host="$a"; fi ;;\n'
            "  esac\n"
            "done\n"
            f'if [ "$host" = "down" ]; then echo \'ssh: connect failed\' >&2; exit 255; fi\n'
            f"while IFS='|' read -r h s; do\n"
            f'  if [ "$h" = "$host" ]; then printf "%s\\n" "$s"; exit 0; fi\n'
            f"done < {hosts_file}\n"
            "exit 0\n"
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    def add_host(name: str, sha: str) -> None:
        hosts[name] = sha
        hosts_file.write_text("".join(f"{n}|{s}\n" for n, s in hosts.items()))
        write_stub()

    def run(*hostnames: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["SSH_CMD"] = str(stub)
        env["SSH_OPTS"] = ""
        return subprocess.run(
            ["bash", str(SCRIPT), *hostnames],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    return add_host, run


def test_identical_checkouts_pass(fleet):
    add, run = fleet
    add("hub", SHA_A)
    add("node2", SHA_A)
    result = run("hub", "node2")
    assert result.returncode == 0, result.stderr
    assert "PASS" in result.stdout


def test_divergent_checkouts_fail(fleet):
    add, run = fleet
    add("hub", SHA_A)
    add("node2", SHA_B)
    result = run("hub", "node2")
    assert result.returncode == 1
    assert "diverges" in result.stderr


def test_unreachable_host_fails(fleet):
    add, run = fleet
    add("hub", SHA_A)
    result = run("hub", "down")
    assert result.returncode == 1
    assert "unreadable" in result.stderr
