"""#5144 — scratch clones hard-failed every hook even with a usable host python3.

A verification checkout has no venv of its own and no main-clone
relationship, so the resolver's steps 2/3 find nothing and every hook
hard-fails "no runnable repo python found" — noise on every node2
verification. The fallback probes python3 on PATH but only accepts it when
it imports the modules the caller named — a dependency-poor interpreter
turning "ran" into "checked nothing" is exactly what the resolver exists
to prevent, so the right-deps check is what licensing the fallback means.

Pin matrix:
- P1  scratch clone + no venv: a deps-qualified python3 resolves (the
  row's exact case — the hook now runs instead of hard-failing)
- P2  python3 missing a required module is rejected and the failure
  message names why — the dependency-poor interpreter never wins
- P3  control: a caller that names no modules gets the exact pre-#5144
  behavior — hard fail even when python3 could run
- P4  control: the checkout venv still wins over the python3 fallback
- P5  control: PYTHON env still wins overall
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "repo-python.sh"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture()
def scratch(tmp_path: Path) -> Path:
    """A scratch clone shape: a git checkout with no venv, plus a bin dir
    carrying a python3 that IS this interpreter (so stdlib modules probe
    positive and invented ones negative)."""
    repo = tmp_path / "scratch"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / "f").write_text("x")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "init")
    return repo


@pytest.fixture()
def fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    return bin_dir


def _run(cwd: Path, bin_dir: Path, *modules: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTHON", None)
    # The fake bin dir first so its python3 wins the PATH probe; the rest of
    # PATH stays for git/bash utilities.
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(SCRIPT), *modules],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def test_p1_deps_qualified_python3_resolves_on_scratch_clone(scratch: Path, fake_bin: Path) -> None:
    # json/os are stdlib — always importable by the fake python3.
    result = _run(scratch, fake_bin, "json", "os")
    print("rc", result.returncode, "out", result.stdout.strip(), "err", result.stderr.strip())
    assert result.returncode == 0
    assert result.stdout.strip() == str(fake_bin / "python3")


def test_p2_python3_missing_module_is_rejected_and_named(scratch: Path, fake_bin: Path) -> None:
    result = _run(scratch, fake_bin, "json", "nonexistent_module_xyz_5144")
    print("rc", result.returncode, "err", result.stderr.strip())
    assert result.returncode == 1
    assert "nonexistent_module_xyz_5144" in result.stderr
    assert "rejected" in result.stderr


def test_p3_control_no_modules_no_fallback(scratch: Path, fake_bin: Path) -> None:
    # The pre-#5144 contract: no module args, no python3 fallback at all —
    # even though this python3 could run anything.
    result = _run(scratch, fake_bin)
    print("rc", result.returncode, "err", result.stderr.strip())
    assert result.returncode == 1
    assert "rejected" not in result.stderr


def test_p4_control_checkout_venv_wins_over_fallback(scratch: Path, fake_bin: Path) -> None:
    venv_py = scratch / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.symlink_to(sys.executable)
    result = _run(scratch, fake_bin, "json")
    print("rc", result.returncode, "out", result.stdout.strip())
    assert result.returncode == 0
    assert result.stdout.strip() == str(venv_py)


def test_p5_control_env_python_wins_overall(scratch: Path, fake_bin: Path) -> None:
    sentinel = scratch / "sentinel-python"
    sentinel.symlink_to(sys.executable)
    result = _run(scratch, fake_bin, "json", env_extra={"PYTHON": str(sentinel)})
    print("rc", result.returncode, "out", result.stdout.strip())
    assert result.returncode == 0
    assert result.stdout.strip() == str(sentinel)
