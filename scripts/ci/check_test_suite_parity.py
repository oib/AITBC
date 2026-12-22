#!/usr/bin/env python3
"""Fail if a discovered test suite is not classified for a gate.

`testpaths` in pyproject.toml lists every suite pytest collects. The Make
targets CI invokes run only some of them, and for a release cycle the gap
silently grew: exchange, wallet, market, api-gateway, trading, security
and property suites were collectable but never ran anywhere. This check pins
testpaths to scripts/ci/test_suites.py so a suite either runs in a gate or
carries a written reason it cannot.

Exits 1 listing every problem found:
  - testpaths entry missing from the classification
  - classified path that no longer exists on disk
  - path classified in two places (fast/nightly and manual overlap is fine —
    manual wins; overlapping fast+nightly is not)

Run: python3 scripts/ci/check_test_suite_parity.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_suites import FAST_SUITES, MANUAL_SUITES, NIGHTLY_SUITES, REPO_ROOT, testpaths

# Directories the disk walk must not descend into: dependency trees and
# non-pytest suites (contracts uses .t.sol, the website ships no pytest).
_WALK_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", "contracts", "website"}


def _git_tracked_test_suites(root: Path) -> list[Path] | None:
    """The ``tests`` directories git sees holding ``test_*.py`` — tracked plus
    staged, never gitignored — or None outside a git repository.

    #5083: the index is the project boundary, same shape as #5005's
    orphan-docs fix. The os.walk scan descends into gitignored in-tree
    virtualenvs (node2's ``venv-poetry/``), vendored checkouts and scratch
    copies whose packages ship their own ``tests/`` directories — false
    uncovered-suite failures on content that is not project content at all.
    In the pre-commit position the index is exactly the commit content, so a
    suite staged for this commit scans and ignored local content never does.
    """
    import subprocess

    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            timeout=30,
        )
        if top.returncode != 0:
            return None
        # ls-files paths are toplevel-relative; when the scan root is not
        # the toplevel the comparison against repo-relative testpaths would
        # misalign, so only the canonical position uses the index.
        if Path(top.stdout.decode().strip()) != Path(root).resolve():
            return None
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--full-name"],
            capture_output=True,
            timeout=30,
        )
    # no git binary at all: fall back to the tree scan
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    suites: set[Path] = set()
    for rel in out.stdout.decode().split("\0"):
        if not rel or not Path(rel).name.startswith("test_") or not rel.endswith(".py"):
            continue
        parts = Path(rel).parts
        if "tests" not in parts:
            continue
        # the nearest enclosing directory named exactly ``tests`` is the suite
        idx = len(parts) - 1 - parts[::-1].index("tests")
        suites.add(Path(*parts[: idx + 1]))
    return sorted(suites)


def uncovered_test_dirs(root: Path | None = None, paths: list[str] | None = None) -> list[str]:
    """``tests`` directories holding pytest files that no testpaths entry covers.

    The testpaths↔classification comparison cannot see a suite nobody ever
    listed — apps/ollama_gate/tests ran in no gate for a day while the check
    printed "parity ok" (#980). A directory named ``tests`` that contains a
    ``test_*.py`` anywhere below it is a pytest suite; it is covered only when
    it is, or sits inside, a testpaths entry. Where a git repository governs
    the tree the candidates come from the index — gitignored content is not
    project content (#5083) — with the tree scan as the non-git fallback.
    """
    root = Path(root) if root is not None else REPO_ROOT
    entries = [Path(p) for p in (testpaths() if paths is None else paths)]

    tracked = _git_tracked_test_suites(root)
    if tracked is not None:
        uncovered: list[str] = []
        for rel in tracked:
            if any(rel == e or e in rel.parents for e in entries):
                continue
            uncovered.append(str(rel))
        return sorted(uncovered)

    uncovered = []
    for dirpath, dirnames, _filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _WALK_SKIP]
        d = Path(dirpath)
        if d.name != "tests":
            continue
        rel = d.relative_to(root)
        if any(rel == e or e in rel.parents for e in entries):
            continue
        if any(d.rglob("test_*.py")):
            uncovered.append(str(rel))
    return sorted(uncovered)


def main() -> int:
    failures: list[str] = []

    classified = set(FAST_SUITES) | set(NIGHTLY_SUITES) | set(MANUAL_SUITES)

    for entry in testpaths():
        if entry not in classified:
            failures.append(f"{entry}: in testpaths but not classified (fast/nightly/manual)")

    for path in sorted(classified):
        if not (REPO_ROOT / path).is_dir():
            failures.append(f"{path}: classified but does not exist on disk")

    dup = set(FAST_SUITES) & set(NIGHTLY_SUITES)
    if dup:
        failures.append(f"classified as both fast and nightly: {sorted(dup)}")

    for d in uncovered_test_dirs():
        failures.append(f"{d}: tests directory on disk but outside every testpaths entry — it runs in no gate")

    if failures:
        print("test suite parity violations:")
        for f in failures:
            print(f"  {f}")
        return 1
    print(
        f"parity ok: {len(testpaths())} testpaths entries, "
        f"{len(FAST_SUITES)} fast, {len(NIGHTLY_SUITES)} nightly, {len(MANUAL_SUITES)} manual"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
