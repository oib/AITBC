#!/usr/bin/env python3
"""Dead docs -> scripts/ path reference check.

Scans `docs/**/*.md` for repo-relative ``scripts/...`` path tokens and fails
on any that do not resolve in this checkout — the gap that let docs keep
telling operators to run scripts that exist in neither repo
(AUDIT-SCR-DOCS-REFERENCE-SCRIPTS-THAT-NO-LONGER-EXIST-NO-GATE-1, #3202).

Scope rules:

- ``docs/archive/`` and ``docs/releases/`` are excluded: they are frozen
  historical records, and dead paths there are accurate history.
- ``aitbc-ops:``-prefixed refs name the sibling ops repo and are skipped —
  they cannot be verified from this checkout.
- The token must start at a path boundary, so ``apps/.../scripts/x`` and
  ``/opt/aitbc-ops/scripts/x`` never match.
- Project-relative refs are indistinguishable from repo-relative ones
  (``cd contracts`` then ``scripts/deploy-x.js``), as are deliberate
  mentions of retired/proposed/never-implemented scripts — those are
  baselined per ``file: ref`` and the list only shrinks.

Usage:
    check_docs_script_refs.py                  # verify against the baseline
    check_docs_script_refs.py --write-baseline # regenerate the baseline
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("docs-script-refs-baseline.txt")

EXCLUDED_PREFIXES = ("docs/archive/", "docs/releases/")

# `scripts/...` at a path boundary: not preceded by a word char, `/`, `.` or
# `-` (kills apps/*/scripts/…, /opt/.../scripts/…, and aitbc-ops:scripts/…
# via the ops: lookbehind), optional ./ prefix, trailing punctuation stripped.
REF_RE = re.compile(r"(?<![\w/.-])(?<!ops:)(?:\./)?scripts/[A-Za-z0-9_./-]+")
TRAILING = ".,);'\"`:]>"


def tracked_docs_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files", "docs"], cwd=ROOT, text=True).splitlines()
    return [f for f in out if f.endswith(".md") and not f.startswith(EXCLUDED_PREFIXES)]


def dead_refs() -> list[str]:
    """Return 'file: scripts/path' entries for refs that do not resolve."""
    dead: list[str] = []
    for f in tracked_docs_files():
        try:
            text = (ROOT / f).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        seen = set()
        for m in REF_RE.finditer(text):
            ref = m.group(0).removeprefix("./").rstrip(TRAILING)
            if ".." in ref or ref in seen:
                continue
            seen.add(ref)
            if not (ROOT / ref).exists():
                dead.append(f"{f}: {ref}")
    return sorted(dead)


def read_baseline() -> list[str]:
    if not BASELINE.exists():
        return []
    return sorted(ln for ln in (ln.strip() for ln in BASELINE.read_text().splitlines()) if ln)


def main() -> int:
    dead = dead_refs()
    if "--write-baseline" in sys.argv:
        BASELINE.write_text("".join(f"{d}\n" for d in dead))
        print(f"wrote {len(dead)} baseline entr{'y' if len(dead) == 1 else 'ies'}")
        return 0

    baseline = set(read_baseline())
    new = [d for d in dead if d not in baseline]
    stale = [b for b in baseline if b not in dead]

    for b in stale:
        print(f"STALE BASELINE (path exists again or ref removed — prune): {b}")
    if new:
        print("Docs reference scripts/ paths that do not exist in this repo:")
        for n in new:
            print(f"  {n}")
        print(
            "\nRepoint the reference (or mark it aitbc-ops:… for the ops repo), "
            "or add it to the baseline with --write-baseline if it is a deliberate "
            "project-relative or historical mention."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
