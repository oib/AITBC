"""#5153 pins — cross-host rung-height parity check.

The audit's second want: a check across hosts — the height list of every
validator must be the same. hub1 was one pin short of applying different
consensus rules than the rest of the fleet at block 69000; the #5131
startup check only looks at files on its own host, so nothing anywhere
compared hosts. These pins drive the checker against a stub ssh serving
curated per-host env content — never the real fleet.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "monitoring" / "check-fleet-rung-parity.sh"

BASE_RUNGS = "\n".join(
    [
        "STATE_TRANSITION_V2_HEIGHT=1",
        "STATE_TRANSITION_V3_HEIGHT=1",
        "STATE_TRANSITION_V15_HEIGHT=1732",
        "STATE_TRANSITION_V33_HEIGHT=46110",
        "STATE_TRANSITION_V35_HEIGHT=69000",
        "STATE_TRANSITION_V39_HEIGHT=69000",
    ]
)


@pytest.fixture()
def fleet(tmp_path):
    """A fake ssh: host -> file content mapping, plus one special 'down' host."""
    hosts: dict[str, str] = {}

    stub = tmp_path / "ssh-stub"
    hosts_file = tmp_path / "hosts"

    def write_stub() -> None:
        stub.write_text(
            "#!/bin/bash\n"
            "# args: [opts...] host command — the host is the first non-option argument\n"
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
            f"while IFS='|' read -r h f; do\n"
            f'  if [ "$h" = "$host" ]; then cat "$f" 2>/dev/null | grep -E \'^STATE_TRANSITION_V[0-9]+_HEIGHT=\' || true; exit 0; fi\n'
            f"done < {hosts_file}\n"
            "exit 0\n"
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    def add_host(name: str, content: str) -> None:
        f = tmp_path / f"env-{name}"
        f.write_text(content + "\n")
        hosts[name] = str(f)
        hosts_file.write_text("".join(f"{n}|{p}\n" for n, p in hosts.items()))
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


class TestParityPasses:
    def test_identical_hosts_pass(self, fleet):
        add, run = fleet
        add("hub1", BASE_RUNGS)
        add("node1", BASE_RUNGS)
        result = run("hub1", "node1")
        assert result.returncode == 0, result.stderr
        assert "PASS" in result.stdout
        assert "6 rung heights identical" in result.stdout

    def test_ordering_differences_do_not_matter(self, fleet):
        """File layout differs across hosts (comments, ordering) — the
        comparison is on the key=value set, not the bytes."""
        add, run = fleet
        add("hub1", BASE_RUNGS)
        lines = BASE_RUNGS.split("\n")
        add("node1", "\n".join(reversed(lines)))
        result = run("hub1", "node1")
        assert result.returncode == 0, result.stderr


class TestParityCatchesDivergence:
    def test_missing_key_fails_and_names_it(self, fleet):
        """The exact #5153 shape: one host lacks v39."""
        add, run = fleet
        add("hub1", BASE_RUNGS)
        add("node1", "\n".join(BASE_RUNGS.split("\n")[:-1]))
        result = run("hub1", "node1")
        assert result.returncode == 1
        assert "STATE_TRANSITION_V39_HEIGHT missing on node1" in result.stderr
        assert "V39" in result.stderr

    def test_divergent_value_fails_with_both_sides(self, fleet):
        add, run = fleet
        add("hub1", BASE_RUNGS)
        add("node1", BASE_RUNGS.replace("V35_HEIGHT=69000", "V35_HEIGHT=69500"))
        result = run("hub1", "node1")
        assert result.returncode == 1
        assert "V35_HEIGHT diverges" in result.stderr
        assert "69000" in result.stderr and "69500" in result.stderr

    def test_extra_key_on_one_host_fails(self, fleet):
        """A key present on only one host is a divergence — a host pinning a
        rung the others never heard of is exactly the silent-split shape."""
        add, run = fleet
        add("hub1", BASE_RUNGS + "\nSTATE_TRANSITION_V43_HEIGHT=70000")
        add("node1", BASE_RUNGS)
        result = run("hub1", "node1")
        assert result.returncode == 1
        assert "missing on node1" in result.stderr


class TestFailureModesAreLoud:
    def test_unreachable_host_fails(self, fleet):
        """A validator that cannot be read means parity unknown — never a pass."""
        add, run = fleet
        add("hub1", BASE_RUNGS)
        result = run("hub1", "down")
        assert result.returncode == 1
        assert "unreadable" in result.stderr

    def test_no_hosts_is_a_failure(self, fleet):
        _add, run = fleet
        result = run()
        assert result.returncode == 1

    def test_host_without_rungs_fails(self, fleet):
        add, run = fleet
        add("hub1", BASE_RUNGS)
        add("node1", "CHAIN_ID=bc-2\n")
        result = run("hub1", "node1")
        assert result.returncode == 1
        assert "no STATE_TRANSITION lines" in result.stderr
