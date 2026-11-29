"""Pins for check-critical-path-tests.sh --update (#3203), third iteration.

Mutation-decisive by construction: the pre-fix script is frozen as test
data in ``tests/ci/fixtures/critical_path_tests_prefix_3203.sh`` and the
comparative pins run BOTH scripts against identical skeleton repos inside
a single test run. The old-behavior half of each comparison is therefore
part of the test itself — a mutation harness that fails to revert the
fixed script (the artifact behind the two mutation-negative bounces) cannot
produce a false green, because reverting the fix makes the new-side
assertions fail while the fixture keeps the old behavior honest. The
old-side assertions also guard the fixture: overwriting it with the fixed
script breaks them loudly.
"""

import shutil
import subprocess
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/ci/check-critical-path-tests.sh"
OLD_SCRIPT = REPO / "tests/ci/fixtures/critical_path_tests_prefix_3203.sh"


def make_repo(tmp_path: Path, name: str, script: Path, manifest: str, modules=(), refs=()) -> Path:
    """Build a minimal repo skeleton the script can run against."""
    root = tmp_path / name
    (root / "scripts/ci").mkdir(parents=True)
    shutil.copy(script, root / "scripts/ci/check-critical-path-tests.sh")
    (root / "scripts/ci/critical-paths.txt").write_text(manifest)
    for rel in modules:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# module\n")
    tdir = root / "tests"
    tdir.mkdir(parents=True, exist_ok=True)
    for i, token in enumerate(refs):
        (tdir / f"test_ref_{i}.py").write_text(f"# references {token}\n")
    return root


def run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "scripts/ci/check-critical-path-tests.sh", *args],
        cwd=root,
        capture_output=True,
        text=True,
    )


def manifest_text(root: Path) -> str:
    return (root / "scripts/ci/critical-paths.txt").read_text()


def pair(tmp_path: Path, manifest: str, modules=(), refs=()):
    """Identical skeletons, one driven by the frozen pre-fix script and one
    by the current one."""
    old = make_repo(tmp_path, "repo_old", OLD_SCRIPT, manifest, modules, refs)
    new = make_repo(tmp_path, "repo_new", SCRIPT, manifest, modules, refs)
    return old, new


class TestComparativeUpdate:
    """Old script vs new script on the same input, in one run. Every test
    pins BOTH sides: the old side must exhibit the bug (else the fixture is
    suspect) and the new side must not (else the fix is missing or reverted).
    """

    def test_vanished_row_dropped_by_old_kept_by_new(self, tmp_path):
        manifest = "pkg/gone_mod.py\t7\npkg/live_mod.py\t1\n"
        old, new = pair(tmp_path, manifest, modules=["pkg/live_mod.py"], refs=["live_mod"])

        proc_old = run(old, "--update")
        out_old = manifest_text(old)
        # The pre-fix behavior this row exists to pin: exit 0, row silently
        # deleted from the manifest.
        assert proc_old.returncode == 0, proc_old.stderr
        assert "pkg/gone_mod.py" not in out_old

        proc_new = run(new, "--update")
        out_new = manifest_text(new)
        assert proc_new.returncode != 0
        assert "kept unscoreable row" in proc_new.stderr
        assert "pkg/gone_mod.py\t7" in out_new  # floor preserved verbatim
        assert "pkg/live_mod.py\t1" in out_new  # live row still updated

    def test_mid_file_comment_dropped_by_old_kept_by_new(self, tmp_path):
        manifest = "# header comment\n\npkg/live_mod.py\t1\n# mid-file note about live_mod\n\npkg/other_mod.py\t1\n"
        old, new = pair(tmp_path, manifest, modules=["pkg/live_mod.py", "pkg/other_mod.py"], refs=["live_mod", "other_mod"])

        proc_old = run(old, "--update")
        out_old = manifest_text(old)
        assert proc_old.returncode == 0, proc_old.stderr
        assert "# mid-file note about live_mod" not in out_old  # the bug

        proc_new = run(new, "--update")
        out_new = manifest_text(new)
        assert proc_new.returncode == 0, proc_new.stderr + proc_new.stdout
        assert "# header comment" in out_new
        assert "# mid-file note about live_mod" in out_new
        lines = [ln for ln in out_new.splitlines() if ln.strip()]
        assert lines.index("# mid-file note about live_mod") < lines.index("pkg/other_mod.py\t1")

    def test_malformed_row_dropped_by_old_kept_by_new(self, tmp_path):
        manifest = "this row has no tab or floor\npkg/live_mod.py\t1\n"
        old, new = pair(tmp_path, manifest, modules=["pkg/live_mod.py"], refs=["live_mod"])

        proc_old = run(old, "--update")
        out_old = manifest_text(old)
        assert proc_old.returncode == 0, proc_old.stderr
        assert "this row has no tab or floor" not in out_old  # silently gone

        proc_new = run(new, "--update")
        out_new = manifest_text(new)
        assert proc_new.returncode != 0
        assert "this row has no tab or floor" in out_new


class TestDirectUpdate:
    """Direct behavior pins on the fixed script (carried from the bounced
    iterations — they are mutation-decisive on their own in a correct
    harness; the comparative class above is the harness-independent proof)."""

    def test_update_preserves_mid_file_comments_and_blanks(self, tmp_path):
        manifest = "# header comment\n\npkg/live_mod.py\t1\n# mid-file note about live_mod\n\npkg/other_mod.py\t1\n"
        root = make_repo(
            tmp_path,
            "repo",
            SCRIPT,
            manifest,
            modules=["pkg/live_mod.py", "pkg/other_mod.py"],
            refs=["live_mod", "other_mod"],
        )
        proc = run(root, "--update")
        assert proc.returncode == 0, proc.stderr + proc.stdout
        out = manifest_text(root)
        assert "# header comment" in out
        assert "# mid-file note about live_mod" in out
        assert "\n\n" in out  # blank separator lines kept
        lines = [ln for ln in out.splitlines() if ln.strip()]
        assert lines.index("# mid-file note about live_mod") < lines.index("pkg/other_mod.py\t1")

    def test_update_refreshes_floor_for_live_row(self, tmp_path):
        manifest = "pkg/live_mod.py\t1\n"
        root = make_repo(tmp_path, "repo", SCRIPT, manifest, modules=["pkg/live_mod.py"], refs=["live_mod"] * 3)
        proc = run(root, "--update")
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "pkg/live_mod.py\t3" in manifest_text(root)

    def test_plain_check_still_fails_on_vanished_path(self, tmp_path):
        root = make_repo(tmp_path, "repo", SCRIPT, "pkg/gone_mod.py\t7\n")
        proc = run(root)
        assert proc.returncode != 0
        assert "no module on disk" in proc.stdout
