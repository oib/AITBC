"""SEC-ORJSON-STAYS-INSTALLED-1 (#5330) — the deploy removes excised packages
and reports drift.

pip install only ever adds or upgrades; orjson stayed installed fleet-wide
after #5325 excised it because nothing ever removes a dropped dependency.
venv-package-hygiene.sh is the removal half: it uninstalls the deliberate-
removal ledger (removed-packages.txt) and reports installed distributions no
requirement set pins. These tests drive the script against scratch fake
venvs — a `bin/python` shim emulating the pip subcommands the script uses —
pinning the script's contract: what it uninstalls, what it skips, what it
reports, and that update.sh actually invokes it.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "deployment" / "venv-package-hygiene.sh"
UPDATE_SH = REPO_ROOT / "scripts" / "deployment" / "update.sh"
REMOVED_LIST = REPO_ROOT / "scripts" / "deployment" / "removed-packages.txt"

SHIM = r"""#!/usr/bin/env bash
# Fake `python -m pip` — state lives in $FAKE_STATE: `installed` holds one
# distribution name per line, `freeze` the exact freeze output, `uninstalled`
# records removal calls.
set -euo pipefail
state="$FAKE_STATE"
args="$*"
case "$args" in
    "-m pip show "*)
        name="${args##*-m pip show }"
        grep -qxF "$name" "$state/installed" 2>/dev/null || exit 1
        echo "Name: $name"; echo "Version: 1.0"
        ;;
    "-m pip uninstall -y "*)
        name="${args##*-m pip uninstall -y }"
        grep -qxF "$name" "$state/installed" 2>/dev/null || exit 1
        echo "$name" >> "$state/uninstalled"
        grep -vxF "$name" "$state/installed" > "$state/installed.tmp" || true
        mv "$state/installed.tmp" "$state/installed"
        ;;
    "-m pip freeze")
        cat "$state/freeze" 2>/dev/null || true
        ;;
    *) exit 1 ;;
esac
"""


def _fake_venv(tmp_path: Path, installed: list[str], freeze: list[str]) -> Path:
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    (state / "installed").write_text("\n".join(installed) + ("\n" if installed else ""))
    (state / "freeze").write_text("\n".join(freeze) + ("\n" if freeze else ""))
    (state / "uninstalled").write_text("")
    python = venv / "bin" / "python"
    python.write_text(SHIM)
    python.chmod(python.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return venv


def _run(
    tmp_path: Path, venv: Path, removed: str, reqs: dict[str, str] | None = None, report_only: bool = False
) -> subprocess.CompletedProcess[str]:
    removed_file = tmp_path / "removed.txt"
    removed_file.write_text(removed)
    env = dict(os.environ)
    env["FAKE_STATE"] = str(tmp_path / "state")
    env["HYGIENE_VENV_DIR"] = str(venv)
    env["HYGIENE_REMOVED_LIST"] = str(removed_file)
    env["AITBC_ROOT"] = str(tmp_path / "repo")
    (tmp_path / "repo").mkdir(exist_ok=True)
    if reqs is not None:
        req_paths = []
        for fname, content in reqs.items():
            rf = tmp_path / "repo" / fname
            rf.write_text(content)
            req_paths.append(str(rf))
        env["HYGIENE_REQUIREMENTS"] = " ".join(req_paths)
    else:
        env["HYGIENE_REQUIREMENTS"] = str(tmp_path / "empty-reqs")
        (tmp_path / "empty-reqs").write_text("")
    if report_only:
        env["HYGIENE_REPORT_ONLY"] = "1"
    return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env)


def _uninstalled(tmp_path: Path) -> list[str]:
    return (tmp_path / "state" / "uninstalled").read_text().split()


# ---------------------------------------------------------------------------
# removal half
# ---------------------------------------------------------------------------


def test_present_excised_package_is_uninstalled(tmp_path):
    venv = _fake_venv(tmp_path, ["orjson", "fastapi"], [])
    r = _run(tmp_path, venv, "orjson  # excised #5325\n")
    assert r.returncode == 0, r.stderr
    assert _uninstalled(tmp_path) == ["orjson"]
    assert "uninstalled orjson" in r.stdout


def test_absent_excised_package_is_a_skip_not_an_error(tmp_path):
    venv = _fake_venv(tmp_path, ["fastapi"], [])
    r = _run(tmp_path, venv, "orjson\n")
    assert r.returncode == 0, r.stderr
    assert _uninstalled(tmp_path) == []
    assert "skip orjson" in r.stdout


def test_report_only_uninstalls_nothing_but_says_what_it_would_do(tmp_path):
    venv = _fake_venv(tmp_path, ["orjson"], [])
    r = _run(tmp_path, venv, "orjson\n", report_only=True)
    assert r.returncode == 0
    assert _uninstalled(tmp_path) == []
    assert "would uninstall orjson" in r.stdout


def test_comments_and_blank_lines_in_the_ledger_are_inert(tmp_path):
    venv = _fake_venv(tmp_path, ["orjson"], [])
    r = _run(tmp_path, venv, "# a comment\n\norjson  # trailing\n   \n")
    assert r.returncode == 0
    assert _uninstalled(tmp_path) == ["orjson"]


# ---------------------------------------------------------------------------
# drift report half
# ---------------------------------------------------------------------------


def test_unpinned_distribution_is_reported_as_drift(tmp_path):
    venv = _fake_venv(tmp_path, [], ["orjson==3.11.9", "fastapi==0.136.3"])
    r = _run(tmp_path, venv, "", reqs={"requirements.txt": "fastapi==0.136.3\n"})
    assert r.returncode == 0  # drift never fatal
    assert "drift: orjson==3.11.9" in r.stderr
    assert "drift: fastapi" not in r.stderr


def test_requirements_covered_and_toolchain_are_not_drift(tmp_path):
    venv = _fake_venv(tmp_path, [], ["fastapi==0.136.3", "pip==24.0", "setuptools==70.0", "wheel==0.43"])
    r = _run(tmp_path, venv, "", reqs={"requirements.txt": "fastapi==0.136.3\n"})
    assert "drift" not in r.stderr
    assert "no drift" in r.stdout


def test_repo_local_path_installs_are_not_drift(tmp_path):
    venv = _fake_venv(tmp_path, [], [])
    # freeze lines referencing AITBC_ROOT (the scratch repo path) are the
    # deployment itself — editable and non-editable forms both exempt.
    aitbc_root = str(tmp_path / "repo")
    freeze = [f"aitbc-shared @ file://{aitbc_root}/packages/py/aitbc-shared", "-e git+x#egg=aitbc"]
    state = tmp_path / "state"
    state.joinpath("freeze").write_text("\n".join(freeze) + "\n")
    r = _run(tmp_path, venv, "", reqs={"requirements.txt": "fastapi==1\n"})
    assert "drift: aitbc-shared" not in r.stderr


def test_name_normalization_case_and_underscores(tmp_path):
    venv = _fake_venv(tmp_path, [], ["Typing_Extensions==4.12"])
    r = _run(tmp_path, venv, "", reqs={"requirements.txt": "typing-extensions==4.12\n"})
    assert "drift" not in r.stderr


# ---------------------------------------------------------------------------
# wiring + ledger pins
# ---------------------------------------------------------------------------


def test_update_sh_invokes_the_hygiene_script_after_install():
    src = UPDATE_SH.read_text()
    assert "venv-package-hygiene.sh" in src
    # invoked inside the dependency-install step, after the path packages
    assert src.index("install-path-packages.sh") < src.index("venv-package-hygiene.sh")


def test_the_removal_ledger_names_orjson():
    entries = [line.split("#")[0].strip() for line in REMOVED_LIST.read_text().splitlines() if line.split("#")[0].strip()]
    assert "orjson" in entries


def test_orjson_stays_excised_from_requirements():
    # the removal would be pointless if a requirement still pulled it back
    for req in REPO_ROOT.glob("requirements*.txt"):
        assert "orjson" not in req.read_text().lower(), req
