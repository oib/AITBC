"""Pins for #3191 — mutation spots must never touch the live tree.

``scripts/security/mutation_spots.py`` runs nightly as root against
``/opt/aitbc``. Before the fix it wrote deliberately-weakened security
checks into that live checkout for up to 600s per spot, and a SIGTERM
skipped the ``finally`` restore entirely. These tests pin the three
properties of the fix:

* mutations land in a throwaway ``git worktree`` scratch copy, never in
  ``REPO_ROOT``;
* SIGTERM/SIGINT/SIGHUP surface as ``KeyboardInterrupt`` so ``finally``
  cleanup (file restore + scratch removal) still runs;
* the scratch copy is removed on success, on interrupt, and on error.
"""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "security"))

import mutation_spots  # noqa: E402


@pytest.fixture()
def scratch_dir(tmp_path: Path) -> Path:
    d = tmp_path / "scratch"
    d.mkdir()
    return d


def _fake_spot(root_file: Path) -> mutation_spots.MutationSpot:
    rel = "spot_target.txt"
    root_file.write_text("alpha beta gamma\n")
    return mutation_spots.MutationSpot(
        name="test_spot",
        file=rel,
        old="beta",
        new="BETA-WEAKENED",
        pin="tests/security/unit/test_mutation_spots_scratch.py::test_never_collected",
        why="test fixture",
    )


def test_run_spot_mutates_scratch_copy_not_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The weakened bytes exist only inside the scratch root, and the
    original bytes are restored there before run_spot returns."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = scratch / "spot_target.txt"
    spot = _fake_spot(target)

    seen_during_run: dict[str, object] = {}
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if "-m" in cmd and "pytest" in cmd:
            seen_during_run["cwd"] = Path(kwargs["cwd"])
            seen_during_run["content_during_mutation"] = target.read_text()
            return SimpleNamespace(returncode=1, stdout="1 failed")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(mutation_spots.subprocess, "run", fake_run)

    result = mutation_spots.run_spot(spot, "python", scratch)

    assert result == "PASS"
    assert seen_during_run["cwd"] == scratch
    # Weakened code was live *inside the scratch copy* while pytest ran…
    assert "BETA-WEAKENED" in seen_during_run["content_during_mutation"]
    # …and original bytes were restored before returning.
    assert target.read_text() == "alpha beta gamma\n"


def test_run_spot_skip_leaves_file_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = scratch / "spot_target.txt"
    spot = _fake_spot(target)
    bad = mutation_spots.MutationSpot(name="drifted", file=spot.file, old="not-present", new="x", pin=spot.pin, why="drift")
    monkeypatch.setattr(
        mutation_spots.subprocess,
        "run",
        lambda *a, **k: pytest.fail("pytest must not run for a SKIP spot"),
    )
    assert mutation_spots.run_spot(bad, "python", scratch).startswith("SKIP")
    assert target.read_text() == "alpha beta gamma\n"


def test_signal_handlers_raise_keyboardinterrupt() -> None:
    """SIGTERM/SIGINT/SIGHUP must surface as KeyboardInterrupt so the
    ``finally`` restore/cleanup path runs instead of instant death."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    mutation_spots._install_signal_handlers()
    try:
        for sig in saved:
            with pytest.raises(KeyboardInterrupt):
                signal.getsignal(sig)(sig, None)  # type: ignore[misc]
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def test_main_cleans_scratch_on_keyboardinterrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_dir: Path) -> None:
    """A SIGTERM mid-spot (KeyboardInterrupt out of run_spot) must still
    remove the scratch copy — the live tree was never touched anyway."""
    monkeypatch.setattr(mutation_spots, "_make_scratch_copy", lambda: scratch_dir)
    monkeypatch.setattr(mutation_spots, "_python", lambda: "python")
    monkeypatch.setattr(sys, "argv", ["mutation_spots.py"])
    monkeypatch.setattr(
        mutation_spots,
        "run_spot",
        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt("SIGTERM")),
    )
    assert mutation_spots.main() == 130
    assert not scratch_dir.exists()
    assert mutation_spots._SCRATCH_ROOT is None


def test_main_removes_scratch_after_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch_dir: Path) -> None:
    seen_roots: list[Path] = []

    def fake_run_spot(spot, python, root):
        seen_roots.append(root)
        return "PASS"

    monkeypatch.setattr(mutation_spots, "_make_scratch_copy", lambda: scratch_dir)
    monkeypatch.setattr(mutation_spots, "_python", lambda: "python")
    monkeypatch.setattr(mutation_spots, "run_spot", fake_run_spot)
    monkeypatch.setattr(sys, "argv", ["mutation_spots.py"])
    assert mutation_spots.main() == 0
    # Every spot ran against the scratch copy — never REPO_ROOT (#3191).
    assert seen_roots and all(r == scratch_dir for r in seen_roots)
    assert not scratch_dir.exists()


def test_scratch_parent_prefers_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#4602 — an explicit ops override wins over the built-in preferred dirs."""
    preferred = tmp_path / "preferred"
    preferred.mkdir()
    monkeypatch.setattr(mutation_spots, "_PREFERRED_SCRATCH_DIRS", (preferred,))
    env_dir = tmp_path / "envdir"
    env_dir.mkdir()
    monkeypatch.setenv(mutation_spots._SCRATCH_DIR_ENV, str(env_dir))
    assert mutation_spots._scratch_parent() == str(env_dir)


def test_scratch_parent_falls_back_to_preferred(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#4602 — missing/unusable candidates are skipped in order."""
    preferred = tmp_path / "nvme-like"
    preferred.mkdir()
    monkeypatch.setattr(mutation_spots, "_PREFERRED_SCRATCH_DIRS", (tmp_path / "missing", preferred))
    monkeypatch.delenv(mutation_spots._SCRATCH_DIR_ENV, raising=False)
    assert mutation_spots._scratch_parent() == str(preferred)


def test_scratch_parent_none_when_nothing_usable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mutation_spots, "_PREFERRED_SCRATCH_DIRS", ())
    monkeypatch.delenv(mutation_spots._SCRATCH_DIR_ENV, raising=False)
    assert mutation_spots._scratch_parent() is None


def test_make_scratch_copy_lands_under_scratch_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#4602 — the mkdtemp dir argument is the resolved scratch parent, so the
    worktree lands on the ops-approved disk instead of the default tempdir."""
    parent = tmp_path / "scratch-parent"
    parent.mkdir()
    monkeypatch.setenv(mutation_spots._SCRATCH_DIR_ENV, str(parent))
    monkeypatch.setattr(
        mutation_spots.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    scratch = mutation_spots._make_scratch_copy()
    try:
        assert scratch.parent == parent
        assert scratch.name.startswith("aitbc-mutation-spots-")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# The real `git worktree add` below is budgeted at _WORKTREE_ADD_TIMEOUT inside
# mutation_spots; the pytest timeout must cover add + remove + margin or a
# cold-boot IO stall gets killed mid-checkout (#4602).
@pytest.mark.timeout(mutation_spots._WORKTREE_ADD_TIMEOUT + mutation_spots._WORKTREE_REMOVE_TIMEOUT + 60)
def test_make_scratch_copy_is_real_worktree() -> None:
    """The scratch copy is an actual `git worktree` of the repo at HEAD —
    pins inside it resolve the checkout under test via pytest pythonpath."""
    scratch = mutation_spots._make_scratch_copy()
    try:
        assert scratch.is_dir()
        head = subprocess.run(
            ["git", "-C", str(scratch), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        repo_head = subprocess.run(
            ["git", "-C", str(mutation_spots.REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert head == repo_head
        # The mutated file a spot targets exists in the scratch copy.
        assert (scratch / "aitbc" / "rate_limiting.py").is_file()
    finally:
        mutation_spots._SCRATCH_ROOT = scratch
        mutation_spots._remove_scratch(scratch)
    assert not scratch.exists()
