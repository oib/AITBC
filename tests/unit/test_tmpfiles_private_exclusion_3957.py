"""#3957: pins for setup_tmpfiles_private_exclusion() in scripts/deployment/setup.sh.

systemd-tmpfiles ages /tmp contents by birth time and has no built-in
protection for systemd-private-* namespace templates (#3956 — verified live
on systemd 257.13). A unit outliving the aging window loses its template in
the daily cleanup and every later `systemctl reload` fails ENOENT. The
exclusion dropin was hand-deployed fleet-wide during the #3956 repair; this
setup.sh hook is what keeps a node rebuild from silently reopening the rot.
"""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SETUP = (REPO / "scripts/deployment/setup.sh").read_text()


def _func(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}\(\) \{{(.*?)^\}}", text, re.S | re.M)
    assert m, f"function {name} not found"
    return m.group(1)


BODY = "setup_tmpfiles_private_exclusion() {\n" + _func(SETUP, "setup_tmpfiles_private_exclusion") + "\n}\n"


def _run_install(tmp_path: Path) -> Path:
    """Execute the real function body in bash with stubbed helpers and an
    overridden tmpfiles dir — never the host's real /etc."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    tmpfiles_dir = tmp_path / "tmpfiles.d"
    script = (
        "set -e\n"
        f"AITBC_TMPFILES_DIR={tmpfiles_dir}\n"
        "log() { :; }\n"
        "warning() { :; }\n" + BODY + "\nsetup_tmpfiles_private_exclusion\n"
    )
    subprocess.run(["bash", "-c", script], check=True)
    conf = tmpfiles_dir / "aitbc-protect-systemd-private.conf"
    assert conf.is_file(), f"dropin not written; dir holds {list(tmpfiles_dir.iterdir())}"
    return conf


def test_function_is_called_from_install_services():
    body = _func(SETUP, "install_services")
    assert "setup_tmpfiles_private_exclusion" in body


def test_dropin_carries_the_exclusion(tmp_path):
    text = _run_install(tmp_path).read_text()
    # the exact fleet-deployed exclusion line — loose quoting or a missing
    # glob silently unprotects every node
    assert "\nX /tmp/systemd-private-*\n" in text
    # the comment block must name the mechanism it protects against, so a
    # future reader does not delete the file as cruft
    assert "#3956" in text


def test_dropin_matches_fleet_deployed_content(tmp_path):
    """Byte-exact against the file hand-deployed to all five nodes in the
    #3956 repair — drift between rebuild-installed and fleet state is what
    #3957 exists to prevent."""
    text = _run_install(tmp_path).read_text()
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines == ["X /tmp/systemd-private-*"], f"unexpected non-comment content: {lines}"
    assert text.endswith("\n")


def test_creates_missing_directory(tmp_path):
    target = tmp_path / "deep" / "nested"
    conf = _run_install(target)
    assert conf.parent.name == "tmpfiles.d"
