"""#3195: sudoers unit grants must name concrete units, not `aitbc-*`.

A sudoers `*` in argument position matches spaces, so
`systemctl start aitbc-*` also matched
`systemctl start aitbc-x.service ssh.service` — NOPASSWD root start/stop of
ANY unit (debug-shell included). Both scripts that write
`/etc/sudoers.d/aitbc-dev` now enumerate the host's aitbc units and emit
one concrete grant per unit per verb.
"""

import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLEAN = REPO / "scripts" / "utils" / "clean-sudoers-fix.sh"
SETUP = REPO / "scripts" / "utils" / "setup-dev-permissions.sh"

_UNIT_WILDCARD = re.compile(r"systemctl (start|stop|restart|status|is-active) aitbc-\*")
_JOURNAL_WILDCARD = re.compile(r"journalctl -u aitbc-\*")


def _code(path: Path) -> str:
    return "\n".join(line.split("#", 1)[0] for line in path.read_text().splitlines())


def test_no_unit_wildcard_grants_in_either_script():
    for path in (CLEAN, SETUP):
        code = _code(path)
        assert not _UNIT_WILDCARD.search(code), path.name
        assert not _JOURNAL_WILDCARD.search(code), path.name


def test_both_scripts_enumerate_units():
    for path in (CLEAN, SETUP):
        assert "list-unit-files 'aitbc-*'" in _code(path), path.name


def _stub(tmp_path: Path, name: str, body: str) -> None:
    f = tmp_path / "bin" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"#!/bin/bash\n{body}")
    f.chmod(0o755)


def test_clean_sudoers_emits_concrete_grants(tmp_path):
    """Run the real script against stubbed systemctl/visudo/install and
    inspect the sudoers file it would install."""
    sudoers_dir = tmp_path / "sudoers.d"
    _stub(
        tmp_path,
        "systemctl",
        'case "$1" in list-unit-files) '
        "printf 'aitbc-alpha.service enabled\\n"
        "aitbc-beta.timer enabled\\n"
        "ssh.service enabled\\n"
        "aitbc-gamma.socket enabled\\n' ;; esac",
    )
    _stub(tmp_path, "visudo", "exit 0")
    # install -m 0440 -o root -g root SRC DST — keep only SRC DST.
    _stub(tmp_path, "install", 'src="${@: -2:1}"; dst="${@: -1}"; cp "$src" "$dst"')

    env = {
        **os.environ,
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin",
        "AITBC_SUDOERS_DIR": str(sudoers_dir),
    }
    r = subprocess.run(["bash", str(CLEAN)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr

    out = (sudoers_dir / "aitbc-dev").read_text()
    # Concrete grants for real units, all five verbs.
    for unit in ("aitbc-alpha.service", "aitbc-beta.timer"):
        for verb in ("start", "stop", "restart", "status", "is-active"):
            assert f"systemctl {verb} {unit}" in out, (verb, unit)
    # ssh.service and the .socket unit are not aitbc-managed — no grants.
    assert "ssh.service" not in out
    assert "aitbc-gamma.socket" not in out
    # journalctl grants are concrete too.
    assert "journalctl -u aitbc-alpha.service" in out
    assert not _UNIT_WILDCARD.search(out)
    assert not _JOURNAL_WILDCARD.search(out)


def test_clean_sudoers_no_units_still_valid(tmp_path):
    sudoers_dir = tmp_path / "sudoers.d"
    _stub(tmp_path, "systemctl", "case \"$1\" in list-unit-files) printf '' ;; esac")
    _stub(tmp_path, "visudo", "exit 0")
    _stub(tmp_path, "install", 'cp "${@: -2:1}" "${@: -1}"')
    env = {
        **os.environ,
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin",
        "AITBC_SUDOERS_DIR": str(sudoers_dir),
    }
    r = subprocess.run(["bash", str(CLEAN)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = (sudoers_dir / "aitbc-dev").read_text()
    assert "daemon-reload" in out
    assert "no aitbc-* units installed" in out
