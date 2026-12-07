#!/usr/bin/env python3
"""Fail-open blocker-check ratchet (#4423).

A blocker check answers "is something already pending, locked, claimed or
exceeded?". When its ``except`` handler returns a falsy constant (``False``,
``0``, ``None``, ``""``, an empty container) or a bare ``return``, a read
error reads as "nothing in the way" and the guarded action goes ahead —
the #4379 shape (``protocol_transfer_pending`` siblings swallowing the
read error and admitting a pooled duplicate stake).

This gate scans every tracked non-test ``.py`` file for blocker-named
functions (``*_pending*``, ``*_exceeded``, ``*_locked``, ``*_claimed``,
``*_seen``, ``*_exists``, ``*_used``, ``*_spent``, ``*_expired``, and
``is_/has_/was_`` predicates over the same words — permission checks that
deny on error are a different, safe shape and are not matched) whose
``except`` handler returns falsy. Hits are baselined in
``scripts/ci/failopen-guards-baseline.txt``; the gate fails on NEW hits
only, so the known candidates can be triaged down over sweeps without
blocking unrelated work.

Deliberate cases carry an inline marker on the ``def`` line, the
``except`` line, or the falsy ``return`` line::

    def _pending_x(...):  # fail-open-ok: <reason>

Regenerate the baseline after triage shrinks it::

    python3 scripts/ci/check-failopen-guards.py --update
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "scripts" / "ci" / "failopen-guards-baseline.txt"

# Blocker-name pattern — the audit's failopen_scan_blocker.py GUARD regex,
# kept verbatim so the seeded baseline reproduces the 7 Dec candidate set.
# Permission-shaped names (verify_*, *_allowed, *_ok, has_permission) deny
# on error and are intentionally absent.
GUARD = re.compile(
    r"(_(pending|exceeded|locked|claimed|seen|exists|duplicate|dup|in_flight|inflight|used|spent|replayed|reserved|busy|blocked|frozen|banned|revoked|expired|quarantined)$"
    r"|^(is|has|was)_.*(pending|locked|claimed|seen|duplicate|replay|spent|revoked|frozen|blocked|banned|expired|used)"
    r"|pending)"
)

FAIL_OPEN_OK = "fail-open-ok"


def _is_test_path(path: str) -> bool:
    return "/tests/" in path or path.startswith("tests/") or "/test_" in path


def _falsy_return(node: ast.AST) -> bool:
    """True when the handler body returns a falsy constant or bare return."""
    for n in ast.walk(node):
        if isinstance(n, ast.Return):
            v = n.value
            if v is None:
                return True
            if isinstance(v, ast.Constant) and v.value in (False, 0, None, "", 0.0):
                return True
            if isinstance(v, (ast.List, ast.Tuple, ast.Set, ast.Dict)) and not getattr(v, "elts", getattr(v, "keys", [1])):
                return True
    return False


def _marked(lines: list[str], *nodes: ast.AST) -> bool:
    for node in nodes:
        for lineno in range(node.lineno, (node.end_lineno or node.lineno) + 1):
            if FAIL_OPEN_OK in lines[lineno - 1]:
                return True
    return False


def _hits_in_file(path: Path) -> set[str]:
    """``funcname`` set for blocker-named functions with a falsy except."""
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()
    lines = source.splitlines()
    hits: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not GUARD.search(fn.name):
            continue
        for handler in ast.walk(fn):
            if not isinstance(handler, ast.ExceptHandler):
                continue
            if not _falsy_return(ast.Module(body=handler.body, type_ignores=[])):
                continue
            # The marker may sit on the def line, the except line, or any
            # line of the falsy return statement inside the handler.
            returns = [
                n
                for n in ast.walk(handler)
                if isinstance(n, ast.Return)
                and (
                    n.value is None
                    or (isinstance(n.value, ast.Constant) and n.value.value in (False, 0, None, "", 0.0))
                    or (
                        isinstance(n.value, (ast.List, ast.Tuple, ast.Set, ast.Dict))
                        and not getattr(n.value, "elts", getattr(n.value, "keys", [1]))
                    )
                )
            ]
            if _marked(lines, fn, handler, *returns):
                continue
            hits.add(fn.name)
            break
    return hits


def scan() -> dict[str, set[str]]:
    """{repo-relative path: {funcname, ...}} for every fail-open hit."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "*.py"],
        capture_output=True,
        text=True,
        check=True,
    )
    result: dict[str, set[str]] = {}
    for rel in out.stdout.split():
        if _is_test_path(rel):
            continue
        funcs = _hits_in_file(REPO_ROOT / rel)
        if funcs:
            result[rel] = funcs
    return result


def _flatten(hits: dict[str, set[str]]) -> set[str]:
    return {f"{path}::{func}" for path, funcs in hits.items() for func in funcs}


def main() -> int:
    update = "--update" in sys.argv[1:]
    current = _flatten(scan())

    if update:
        BASELINE.write_text("".join(f"{h}\n" for h in sorted(current)))
        print(f"failopen-guards baseline updated: {len(current)} hits")
        return 0

    baseline = {line.strip() for line in BASELINE.read_text().splitlines() if line.strip()} if BASELINE.exists() else set()
    new = sorted(current - baseline)
    fixed = sorted(baseline - current)

    for hit in new:
        print(f"fail-open guard: NEW {hit}")
    for hit in fixed:
        print(f"fail-open guard: resolved {hit} — run check-failopen-guards.py --update")

    if new:
        print(
            f"\n{len(new)} new fail-open blocker check(s). An except handler "
            "that returns falsy reads an error as 'nothing in the way' "
            "(#4379 shape). Fix the handler to fail closed, or mark a "
            "deliberate case with `# fail-open-ok: <reason>`."
        )
        return 1
    print(f"failopen-guards ratchet: no new hits ({len(current)} baselined)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
