#!/usr/bin/env python3
"""Static gate that fails on production `assert` and `print()` calls."""

import ast
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "ci" / "assert-print-baseline.txt"
# Directories that are never production service code. Compared against the
# path *relative to ROOT* — matching on absolute parts used to let a checkout
# living under e.g. /x/tests/ or /x/venv/ disable the whole gate.
SKIP_DIRS = {
    "tests",
    "test",
    "examples",
    "example",
    "scripts",
    "migrations",
    "alembic",
    "templates",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    ".env",
    "site-packages",
    "node_modules",
    ".git",
    "data",
    "docs",
    "tasks",
    "contracts",
    "website",
    ".github",
    ".gitea",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}


def _is_main_guard(node: ast.AST) -> bool:
    """Return True if node is ``if __name__ == "__main__":``."""
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


class _AssertPrintVisitor(ast.NodeVisitor):
    def __init__(self, *, allow_print_in_main: bool) -> None:
        self.allow_print_in_main = allow_print_in_main
        self.main_guard = False
        self.violations: list[tuple[int, str]] = []

    def visit_If(self, node: ast.If) -> None:
        if _is_main_guard(node):
            old = self.main_guard
            self.main_guard = True
            for stmt in node.body:
                self.visit(stmt)
            self.main_guard = old
            for stmt in node.orelse:
                self.visit(stmt)
        else:
            self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        self.violations.append((node.lineno, "assert"))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == "print":
            if not (self.allow_print_in_main and self.main_guard):
                self.violations.append((node.lineno, "print()"))
        self.generic_visit(node)


def _should_scan(rel: Path) -> bool:
    # Compare parts *relative to ROOT*: testing the absolute path meant a
    # checkout living under e.g. /x/tests/ or /x/venv/ scanned nothing at all.
    for part in rel.parts:
        if part in SKIP_DIRS:
            return False
    if rel.name.startswith("test_") or rel.name.startswith("tests_"):
        return False
    return rel.suffix == ".py"


def _iter_python_files() -> list[Path]:
    """Tracked ``.py`` files via ``git ls-files`` — #4638.

    ``rglob`` walked every vendored tree (``.venv``, ``node_modules``,
    ``.git``) on each push: ~18k stats for ~4.8k tracked files. Only tracked
    files can be part of a push, so the index is the correct universe. A
    scratch tree that is not a git checkout (the unit tests copy this script
    into ``tmp_path``) falls back to ``rglob``; a scratch dir nested inside
    an unrelated checkout must not inherit that repo's file list, hence the
    toplevel check.
    """
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            timeout=30,
        )
        if top.returncode == 0 and listed.returncode == 0 and Path(top.stdout.strip()).resolve() == ROOT.resolve():
            candidates = [ROOT / rel for rel in listed.stdout.decode().split("\0") if rel]
        else:
            candidates = [p for p in ROOT.rglob("*.py") if p.is_file()]
    # git missing or ROOT is not a checkout — the rglob fallback keeps the
    # gate usable in scratch trees and thin archives.
    except (OSError, subprocess.SubprocessError):
        candidates = [p for p in ROOT.rglob("*.py") if p.is_file()]
    return sorted(p for p in candidates if _should_scan(p.relative_to(ROOT)))


def _cache_file() -> Path | None:
    """Per-checkout scan cache inside the git dir (#4638).

    The AST pass over every tracked ``.py`` is the hook's whole cost, and a
    push typically changes a handful of files. Caching per-file violation
    counts keyed on ``(mtime_ns, size)`` keeps the whole-tree signal — every
    file is still accounted for each run — while only changed files are
    re-parsed. The cache lives in ``--absolute-git-dir`` so linked
    worktrees never share entries; a non-git scratch tree gets no cache.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if out.returncode == 0:
            return Path(out.stdout.strip()) / "assert-print-scan-cache.json"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _load_scan_cache(cache_path: Path | None) -> dict[str, list]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        loaded = json.loads(cache_path.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _scan_file(path: Path, cache: dict[str, list], new_cache: dict[str, list]) -> tuple[int, bool]:
    """AST-scan one file through the stat-keyed cache.

    Returns ``(violation_count, had_syntax_error)``. A file tracked in the
    index but deleted in the worktree yields ``(0, False)`` and no cache
    entry — ``rglob`` never yielded these, so there is nothing to scan.
    """
    rel = path.relative_to(ROOT).as_posix()
    try:
        st = path.stat()
    except OSError:
        return 0, False
    stat_key = [st.st_mtime_ns, st.st_size]
    hit = cache.get(rel)
    if hit is not None and hit[:2] == stat_key:
        new_cache[rel] = hit
        return int(hit[2]), bool(hit[3])
    try:
        tree = ast.parse(path.read_text(), str(path))
    except FileNotFoundError:
        return 0, False
    except SyntaxError:
        new_cache[rel] = [*stat_key, 0, True]
        return 0, True
    visitor = _AssertPrintVisitor(allow_print_in_main=True)
    visitor.visit(tree)
    count = len(visitor.violations)
    new_cache[rel] = [*stat_key, count, False]
    return count, False


def _scan() -> tuple[dict[str, int], list[str]]:
    """Return (violations per file, error lines)."""
    per_file: dict[str, int] = {}
    errors: list[str] = []
    cache_path = _cache_file()
    cache = _load_scan_cache(cache_path)
    new_cache: dict[str, list] = {}
    for path in _iter_python_files():
        count, had_error = _scan_file(path, cache, new_cache)
        if had_error:
            errors.append(f"syntax error in {path}")
            continue
        if count:
            rel = path.relative_to(ROOT).as_posix()
            per_file[rel] = per_file.get(rel, 0) + count
    if cache_path is not None:
        try:
            cache_path.write_text(json.dumps(new_cache, separators=(",", ":")))
        except OSError:
            pass
    return per_file, errors


def _read_baseline() -> dict[str, int]:
    baseline: dict[str, int] = {}
    if not BASELINE.is_file():
        return baseline
    for line in BASELINE.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        count_s, _, path = line.partition(" ")
        try:
            baseline[path.strip()] = int(count_s)
        except ValueError:
            continue
    return baseline


def main(argv: list[str]) -> int:
    if "--update" in argv:
        per_file, errors = _scan()
        for err in errors:
            print(err)
        lines = [f"{count:6d} {path}" for path, count in sorted(per_file.items())]
        BASELINE.write_text("\n".join(lines) + ("\n" if lines else ""))
        print(f"baseline updated: {BASELINE} ({sum(per_file.values())} violations in {len(per_file)} files)")
        return 1 if errors else 0

    per_file, errors = _scan()
    for err in errors:
        print(err)
    if errors:
        return 2

    baseline = _read_baseline()
    new_violations = {p: c for p, c in per_file.items() if c > baseline.get(p, 0)}
    if new_violations:
        total = 0
        for path in sorted(new_violations):
            count = per_file[path]
            allowed = baseline.get(path, 0)
            total += count - allowed
            print(f"{path}: {count} assert/print violation(s) (baseline allows {allowed})")
        print(f"Found {total} new production assert/print violation(s)")
        return 1

    remaining = sum(baseline.values()) - sum(min(c, baseline[p]) for p, c in per_file.items() if p in baseline)
    print(f"OK: no new assert/print violations ({sum(per_file.values())} known, baseline {remaining} stale entries)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
