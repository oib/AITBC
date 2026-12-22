"""CI-PARITY-DISK-WALK-GITIGNORE-1 (#5083) — the parity disk-walk must respect the gitignore boundary.

``uncovered_test_dirs`` os.walks the whole checkout blind to gitignore.
On node2, /opt/aitbc carries an in-tree ``venv-poetry/`` — a gitignored
virtualenv whose vendored packages ship their own ``tests/`` directories
— and every node2 verification run of tests/ci mints false
uncovered-suite failures on project content that is not project content
at all. Same defect family as #5005 (orphan-docs), same fix shape:
collect candidates from ``git ls-files`` where a git repository governs
the tree, falling back to the tree scan only outside one.
"""

import importlib.util
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_test_suite_parity.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_test_suite_parity", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _make_repo(tmp_path: Path) -> Path:
    """A scratch git repo with one tracked, covered suite."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    suite = tmp_path / "apps" / "oldapp" / "tests"
    suite.mkdir(parents=True)
    (suite / "test_old.py").write_text("def test_old(): pass\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_gitignored_venv_tests_dir_is_not_a_suite(tmp_path):
    """Attack pin: a gitignored in-tree virtualenv vendoring packages with
    their own tests/ directories — exactly the node2 shape. Not project
    content; must not be reported."""
    root = _make_repo(tmp_path)
    vendored = root / "venv-poetry" / "lib" / "python3.13" / "site-packages" / "somepkg" / "tests"
    vendored.mkdir(parents=True)
    (vendored / "test_vendored.py").write_text("def test_vendored(): pass\n")
    (root / ".gitignore").write_text("venv-poetry/\n")

    parity = _load()
    uncovered = parity.uncovered_test_dirs(root=root, paths=["apps/oldapp/tests"])
    assert uncovered == [], f"gitignored venv content minted false uncovered suites: {uncovered}"


def test_untracked_but_present_new_suite_still_reports_outside_git(tmp_path):
    """Control: the non-git fallback keeps the current tree-scan behavior —
    no git repo, everything visible."""
    suite = tmp_path / "apps" / "newapp" / "tests"
    suite.mkdir(parents=True)
    (suite / "test_x.py").write_text("def test_x(): pass\n")
    parity = _load()
    assert parity.uncovered_test_dirs(root=tmp_path, paths=[]) == ["apps/newapp/tests"]


def test_tracked_unlisted_suite_still_reports_inside_git(tmp_path):
    """Control: the #980 detection must survive the boundary — a genuinely
    unlisted TRACKED suite in a git repo is still a parity violation."""
    root = _make_repo(tmp_path)
    newsuite = root / "apps" / "newapp" / "tests"
    newsuite.mkdir(parents=True)
    (newsuite / "test_x.py").write_text("def test_x(): pass\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "add newapp")

    parity = _load()
    assert parity.uncovered_test_dirs(root=root, paths=["apps/oldapp/tests"]) == ["apps/newapp/tests"]
