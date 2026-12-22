"""#5005 — HOOK-ORPHAN-DOCS-GITIGNORE-1 pins.

`check_orphan_docs.py` collected its file list with `ROOT.rglob("*.md")` —
the whole working tree, gitignore or not. Scratch trees, vendored copies,
agent workspaces: any gitignored `.md` became a NEW ORPHAN and blocked
landings, and the `_PRUNED_PARTS` heuristic could never enumerate every
shape a local tree takes. The project boundary is the git index, not the
filesystem: tracked files plus staged newcomers are the project's docs;
ignored content is definitionally not.

Pins drive the real scan in throwaway git repos.
"""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def orphan_scanner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_orphan_docs", REPO_ROOT / "scripts" / "docs" / "check_orphan_docs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo)] + list(args), check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path):
    """A minimal git repo: one linked pair of real docs (index -> real),
    so the only orphans in play are the ones each pin plants."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    docs = repo / "pages"
    docs.mkdir()
    (docs / "real.md").write_text("# real\n")
    (docs / "index.md").write_text("# index\n[real](real.md)\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "pages")
    return repo


def test_p1_gitignored_tree_is_not_scanned(orphan_scanner, repo):
    """The defect verbatim: an ignored scratch doc must never appear in the
    scan — not as an orphan, not at all."""
    scratch = repo / "scratch"
    scratch.mkdir()
    (scratch / "note.md").write_text("# scratch note\n")
    (repo / ".gitignore").write_text("scratch/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ignore")

    orphans = orphan_scanner.scan(repo)
    assert not any("note.md" in o for o in orphans), f"gitignored file scanned: {orphans}"


def test_p2_gitignored_outbound_link_does_not_count(orphan_scanner, repo):
    """Symmetry: a link FROM ignored scratch is not project structure — it
    cannot make a tracked orphan look linked."""
    (repo / "pages" / "lonely.md").write_text("# lonely\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "lonely")
    scratch = repo / "scratch"
    scratch.mkdir()
    (scratch / "note.md").write_text("[lonely](../pages/lonely.md)\n")
    (repo / ".gitignore").write_text("scratch/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ignore")

    orphans = orphan_scanner.scan(repo)
    assert any(o.endswith("pages/lonely.md") for o in orphans), (
        "a scratch-tree link must not count as inbound — lonely.md is still an orphan"
    )


def test_p3_staged_newcomer_is_scanned(orphan_scanner, repo):
    """The pre-commit shape: a doc staged for this commit IS project
    content already — the scan must see it (unstaged it is not)."""
    (repo / "pages" / "new.md").write_text("# new\n")
    orphans = orphan_scanner.scan(repo)
    assert not any(o.endswith("pages/new.md") for o in orphans), "unstaged working-tree file is not project content"
    _git(repo, "add", "pages/new.md")
    orphans = orphan_scanner.scan(repo)
    assert any(o.endswith("pages/new.md") for o in orphans), "staged newcomer must be scanned — pre-commit alignment"


def test_p4_tracked_orphan_still_reported(orphan_scanner, repo):
    """Positive control: the check still catches real orphans."""
    (repo / "pages" / "lonely.md").write_text("# lonely\n")
    _git(repo, "add", ".")
    orphans = orphan_scanner.scan(repo)
    assert any(o.endswith("pages/lonely.md") for o in orphans)


def test_p5_linked_tracked_doc_is_not_orphan(orphan_scanner, repo):
    """Control: the fixture's own linked doc never reports."""
    orphans = orphan_scanner.scan(repo)
    assert not any(o.endswith("pages/real.md") for o in orphans)


def test_p6_outside_git_falls_back_to_tree_scan(orphan_scanner, tmp_path):
    """No git repo — the legacy tree scan is the only option and stays."""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "orphan.md").write_text("# orphan\n")
    orphans = orphan_scanner.scan(plain)
    assert any(o.endswith("orphan.md") for o in orphans), "the non-git fallback must keep scanning the tree"
