#!/usr/bin/env python3
"""Orphan-docs check: every .md file should be reachable from another .md file.

Extracts relative links from all Markdown files (inline `[x](y)`,
reference-style `[x][r]`/`[r]: y`, and `<a href="y">`), skipping fenced and
inline code, and resolves each against the source file's directory. A file
with zero inbound links is an orphan.

Expected orphans (release notes, archive, skills, CI templates, READMEs that
sit beside the code they document) are allowed by prefix. Everything else
must either be linked or listed in `orphan-docs-baseline.txt` — the baseline
ratchets: new orphans fail the check, and baseline entries that have since
been linked are reported so the list only shrinks.

Usage:
    check_orphan_docs.py            # verify against the baseline
    check_orphan_docs.py --write-baseline   # regenerate the baseline
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("orphan-docs-baseline.txt")

# Files that are legitimately reached by means other than Markdown links:
# release logs are curated lists, archive is history, skills are loaded by
# tooling, CI templates render outside the docs tree, and src-adjacent
# READMEs are read next to the code they document.
ALLOWED_PREFIXES = (
    "docs/releases/",
    "docs/archive/",
    "skills/",
    ".devin/",  # local agent-tooling config (skills/rules), not web docs
    ".github/",
    ".gitea/",
    "apps/",  # src-adjacent service READMEs are code docs, not web docs
    # tool-generated dirs recreate their README on every run — not docs
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    "node_modules/",
)

# Directory components that never contain project docs: vendored
# dependencies and build/tooling trees are walked by rglob even when
# gitignored, so prune them at collection time (a prefix allowlist cannot
# catch ``packages/node_modules/`` or a ``venv.brokencopy-*/`` backup dir).
_PRUNED_PARTS = {"node_modules", "site-packages", ".git", "dist", "build", ".tox", "__pycache__", ".claude"}


def _is_vendored(rel: Path) -> bool:
    parts = rel.parts[:-1]  # directory components only
    if any(p in _PRUNED_PARTS or p.startswith(("venv", ".venv")) for p in parts):
        return True
    # forge vendored contract dependencies: contracts/lib/, contracts/governance/lib/, ...
    return len(parts) > 1 and parts[0] == "contracts" and "lib" in parts


FENCE = re.compile(r"^(```|~~~)")
INLINE_CODE = re.compile(r"`[^`\n]*`")
INLINE_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)")
REF_USE = re.compile(r"\[[^\]]*\]\[([^\]]+)\]")
REF_DEF = re.compile(r"^\s*\[([^\]]+)\]:\s*(\S+)", re.M)
HTML_LINK = re.compile(r"""<a\s+[^>]*href=["']([^"']+)["']""")


def links_in(text: str) -> list[str]:
    # drop fenced code blocks
    out, in_fence = [], False
    for line in text.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    body = INLINE_CODE.sub("", "\n".join(out))
    refs = {k.lower(): v for k, v in REF_DEF.findall(body)}
    targets = [m.group(1) for m in INLINE_LINK.finditer(body)]
    targets += [refs[m.group(1).lower()] for m in REF_USE.finditer(body) if m.group(1).lower() in refs]
    targets += HTML_LINK.findall(body)
    return targets


def is_relative(target: str) -> bool:
    if "://" in target or target.startswith(("mailto:", "/", "#")):
        return False
    return True


def _resolve_link(f: Path, t: str) -> Path | None:
    """Resolve one relative link target to a .md file, or None when not applicable."""
    if not is_relative(t):
        return None
    t = t.split("#")[0].split("?")[0]
    if not t:
        return None
    resolved = (f.parent / t).resolve()
    if resolved.is_dir() and (resolved / "README.md").exists():
        resolved = resolved / "README.md"
    if resolved.suffix == ".md" and resolved.is_file():
        return resolved
    return None


def _collect_inbound(files: list[Path]) -> set[Path]:
    inbound: set[Path] = set()
    for f in files:
        for t in links_in(f.read_text(errors="replace")):
            resolved = _resolve_link(f, t)
            if resolved is not None:
                inbound.add(resolved)
    return inbound


def _load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    return {ln.strip() for ln in BASELINE.read_text().splitlines() if ln.strip() and not ln.strip().startswith("#")}


def _report(orphans: list[str]) -> int:
    if "--write-baseline" in sys.argv:
        BASELINE.write_text("\n".join(orphans) + ("\n" if orphans else ""))
        print(f"wrote {len(orphans)} orphans to {BASELINE}")
        return 0

    baseline = _load_baseline()

    new = [o for o in orphans if o not in baseline]
    fixed = sorted(baseline - set(orphans))
    rc = 0
    for o in new:
        print(f"NEW ORPHAN: {o}")
        rc = 1
    for o in fixed:
        print(f"baseline entry now linked (remove it): {o}")
        rc = 1
    if rc == 0:
        print(f"orphan-docs check clean — {len(orphans)} known orphans, no new ones")
    else:
        print("link the file from another .md, or list it in the baseline with --write-baseline")
    return rc


def main() -> int:
    files = sorted(f for f in ROOT.rglob("*.md") if not _is_vendored(f.relative_to(ROOT)))
    inbound = _collect_inbound(files)

    orphans = sorted(
        f.relative_to(ROOT).as_posix()
        for f in files
        if f.resolve() not in inbound and not f.relative_to(ROOT).as_posix().startswith(ALLOWED_PREFIXES)
    )

    return _report(orphans)


if __name__ == "__main__":
    sys.exit(main())
