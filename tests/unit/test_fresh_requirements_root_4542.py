"""#4542 — fresh `pip install -r requirements.txt` must see the root package."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORT_SCRIPT = REPO_ROOT / "scripts/ci/export-requirements.sh"
INSTALL_PROFILES = REPO_ROOT / "scripts/deployment/install-profiles.sh"
PATH_PACKAGES = REPO_ROOT / "scripts/utils/install-path-packages.sh"
SETUP_VENV = REPO_ROOT / "scripts/ci/setup-python-venv.sh"
ROOT_REQ = REPO_ROOT / "requirements.txt"


def test_committed_main_requirements_carry_root_and_consistent_path_refs() -> None:
    lines = ROOT_REQ.read_text().splitlines()
    assert "-e ." in lines[:6], "requirements.txt lost the repo-root editable candidate"
    assert lines.index("-e .") < lines.index(next(line for line in lines if line.startswith("./packages/aitbc-shared ")))
    assert not any(line.startswith("-e ./packages/") for line in lines), (
        "path deps must be ordinary direct references once the root is in the resolver graph; "
        "pip treats editable/non-editable direct references to one project as conflicting"
    )
    assert "./packages/aitbc-shared ;" in "\n".join(lines)
    assert "./packages/py/aitbc-errors ;" in "\n".join(lines)


def test_export_script_emits_root_only_for_main_and_rewrites_path_refs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script_dir = repo / "scripts/ci"
    script_dir.mkdir(parents=True)
    script = script_dir / "export-requirements.sh"
    shutil.copy2(EXPORT_SCRIPT, script)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    poetry = bin_dir / "poetry"
    poetry.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path

if sys.argv[1:3] == ["self", "show"]:
    print("poetry-plugin-export (1.10.1)")
    raise SystemExit(0)
if sys.argv[1] != "export":
    raise SystemExit(2)
out = Path(sys.argv[sys.argv.index("-o") + 1])
group = sys.argv[sys.argv.index("--only") + 1]
repo = Path.cwd()
lines = []
if group == "main":
    lines.extend([
        f'-e file://{repo}/packages/aitbc-shared ; python_full_version == "3.13.5"',
        f'-e file://{repo}/packages/py/aitbc-errors ; python_full_version == "3.13.5"',
    ])
lines.extend([
    'pip==99.0 ; python_full_version == "3.13.5"',
    'requests==2.34.2 ; python_full_version == "3.13.5"',
])
out.write_text("\\n".join(lines) + "\\n")
"""
    )
    poetry.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    result = subprocess.run(
        ["bash", str(script)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout

    main_lines = (repo / "requirements.txt").read_text().splitlines()
    assert "-e ." in main_lines[:6]
    assert "./packages/aitbc-shared ;" in "\n".join(main_lines)
    assert "./packages/py/aitbc-errors ;" in "\n".join(main_lines)
    assert not any(line.startswith("-e ./packages/") for line in main_lines)
    assert not any(line.startswith("pip==") for line in main_lines), "toolchain pins stay filtered"

    dev = (repo / "requirements-dev.txt").read_text()
    assert "-e ." not in dev.splitlines()[:6]


def test_profile_installer_adds_root_and_normalises_path_refs() -> None:
    text = INSTALL_PROFILES.read_text()
    assert "printf '%s\\n' \"-e $REPO_ROOT\"" in text
    assert 'sed "s|-e file://$REPO_ROOT/|$REPO_ROOT/|g"' in text
    assert text.index("printf '%s\\n' \"-e $REPO_ROOT\"") < text.index('pip install -r "$REQ_FILE.filtered"')


def test_editable_reinstall_paths_are_dependency_free_and_include_root() -> None:
    path_text = PATH_PACKAGES.read_text()
    assert 'local pip_args=(-e "$REPO_ROOT")' in path_text
    assert '"$py" -m pip install --no-deps "${pip_args[@]}"' in path_text

    setup_text = SETUP_VENV.read_text()
    assert '-e "$REPO_DIR"' in setup_text
    assert '--force-reinstall --no-deps -e "$REPO_DIR"' in setup_text
