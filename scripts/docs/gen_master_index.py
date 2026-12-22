#!/usr/bin/env python3
"""Regenerate docs/MASTER_INDEX.md from the current docs/ tree.

MASTER_INDEX.md claims to be auto-generated but had no generator, so it drifted:
by 2026-09-11 it listed five directories that no longer existed, omitted two that
did, and every per-directory file count was wrong. This script is that generator.

Directory descriptions are hand-written and preserved in DESCRIPTIONS below; a new
directory with no entry is listed with an empty description for someone to fill in.

Per-file inventory (Referenced by, markdown counts) skips ``docs/archive/``; see
``_in_archive`` / ``_iter_docs_md``. The top-level ``archive/`` directory row remains.

Usage:
    python3 scripts/docs/gen_master_index.py           # rewrite MASTER_INDEX.md
    python3 scripts/docs/gen_master_index.py --check   # exit 1 if out of date
"""

import re
import sys
from datetime import date
from pathlib import Path

DESCRIPTIONS = {
    "agent": "Single agent integration and coordination",
    "agent-coordinator": "Agent coordinator service and API docs",
    "agent-sdk": "Agent SDK and communication guide",
    "api": "API integration, usage docs, and generated OpenAPI specs",
    "apps": "Application catalog and per-app landing pages",
    "architecture": "System architecture and design patterns",
    "archive": "Historical documents and archive",
    "audit": "Documentation audit and refresh status",
    "blockchain": "Blockchain node, consensus, networking",
    "ci-cd": "CI/CD pipeline and operations",
    "cli": "Command-line interface reference",
    "contracts": "Smart contract and ZK verification docs",
    "database": "Database schema, RLS, and migration docs",
    "decisions": "Decision log — dated choices with recorded reasons",
    "deployment": "Deployment and infrastructure setup",
    "developer": "Developer-facing quickstarts and integration guides",
    "design": "Design documents and decisions",
    "development": "Developer guides and workflow",
    "features": "Feature specifications and deep dives",
    "getting-started": "New-user onboarding and setup",
    "governance": "Governance and voting documentation",
    "infrastructure": "Infrastructure and migration docs",
    "market": "Market, exchange, and trading docs",
    "meta": "Documentation standards, template, and compliance",
    "mining": "Mining operations and GPU provider docs",
    "ops": "Operational runbooks and key handling",
    "policy": "Operator-approved policies (content, terms)",
    "reference": "Quick lookup: ports, glossary, FAQ",
    "releases": "Release notes, changelogs, and status",
    "scenarios": "End-to-end usage scenarios",
    "security": "Security architecture and audits",
    "testing": "Test suite and validation documentation",
    "troubleshooting": "Troubleshooting guides",
    "ui": "User interface documentation",
    "web": "Website and rendered docs assets",
}

# Per-file paths under docs/archive/ are frozen history (see gen_markdown_inventory);
# MASTER_INDEX catalogs active docs only — no archive/*.md rows or archive link targets.
_ARCHIVE_DIR = "archive"


def _in_archive(md: Path, docs: Path) -> bool:
    try:
        md.relative_to(docs / _ARCHIVE_DIR)
        return True
    except ValueError:
        return False


def _iter_docs_md(docs: Path, *, include_archive: bool = False):
    for md in sorted(docs.rglob("*.md")):
        if not include_archive and _in_archive(md, docs):
            continue
        yield md


ENTRY_POINTS = [
    ("Documentation home", "README.md"),
    ("Getting started", "getting-started/README.md"),
    ("App catalog", "apps/README.md"),
    ("CLI README", "cli/README.md"),
    ("Service ports reference", "reference/SERVICE_PORTS.md"),
    ("Release status", "releases/STATUS.md"),
    ("Docs refresh audit", "audit/DOCS_REFRESH_AUDIT.md"),
]


_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_SKIP_LINK = ("http://", "https://", "mailto:", "#")
_FENCE = re.compile(r"^(```|~~~)")


def _doc_links(md: Path, docs: Path) -> set[Path]:
    """Resolved docs/-relative targets of markdown links in one file."""
    out: set[Path] = set()
    fenced = False
    for line in md.read_text().splitlines():
        if _FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if fenced:
            continue
        for href in _LINK.findall(line):
            href = href.split("#", 1)[0].strip()
            if not href or href.startswith(_SKIP_LINK) or not href.endswith(".md"):
                continue
            target = (md.parent / href).resolve()
            if target.is_file() and docs in target.parents:
                out.add(target)
    return out


def _inbound_graph(docs: Path) -> dict[Path, set[Path]]:
    """{target doc: {referring docs}} across docs/**/*.md relative links.

    MASTER_INDEX.md itself is excluded as a referrer: its generated
    "Referenced by" table would otherwise count its own previous output as
    inbound links, making --check permanently dirty."""
    self_ref = (docs / "MASTER_INDEX.md").resolve()
    inbound: dict[Path, set[Path]] = {}
    for md in _iter_docs_md(docs):
        if md.resolve() == self_ref:
            continue
        for target in _doc_links(md, docs):
            if _in_archive(target, docs):
                continue
            if target != md.resolve():
                inbound.setdefault(target, set()).add(md.resolve())
    return inbound


def _referenced_by(docs: Path, inbound: dict[Path, set[Path]], cap: int = 3) -> list[str]:
    rows = [
        "## Referenced by",
        "",
        "Inbound markdown links per document (top referrers).",
        "",
        "| Document | Referenced by |",
        "|---|---|",
    ]
    for md in _iter_docs_md(docs):
        rel = md.relative_to(docs).as_posix()
        refs = sorted(
            (r for r in inbound.get(md.resolve(), ()) if not _in_archive(r, docs)),
            key=lambda p: p.relative_to(docs).as_posix(),
        )
        if not refs:
            cell = "—"
        else:
            # The table lives in MASTER_INDEX.md at docs/ root: link targets
            # are docs-relative paths, same as the Document column.
            links = [f"[{r.relative_to(docs).as_posix()}]({r.relative_to(docs).as_posix()})" for r in refs[:cap]]
            if len(refs) > cap:
                links.append(f"+{len(refs) - cap} more")
            cell = ", ".join(links)
        rows.append(f"| [{rel}]({rel}) | {cell} |")
    rows.append("")
    return rows


def render(docs: Path) -> str:
    dirs = sorted((p for p in docs.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
    root_files = sorted((p for p in docs.iterdir() if p.is_file()), key=lambda p: p.name.lower())
    total_md = sum(1 for _ in _iter_docs_md(docs))

    tree = ["docs/"] + [f"├── {d.name}/" for d in dirs] + [f"├── {f.name}" for f in root_files[:-1]]
    if root_files:
        tree.append(f"└── {root_files[-1].name}")

    rows = []
    for d in dirs:
        count = sum(1 for _ in d.rglob("*.md"))
        desc = DESCRIPTIONS.get(d.name, "")
        if d.name == _ARCHIVE_DIR:
            desc = f"{desc.rstrip('.')}; ignore for navigation (pre-delete)."
            rows.append(f"| `{d.name}/` | {count} | {desc} |")
        else:
            rows.append(f"| [{d.name}]({d.name}/) | {count} | {desc} |")

    lines = [
        "# AITBC Documentation Master Index",
        "",
        "**Complete catalog of all documentation files and directories**",
        "",
        f"**Last Updated**: {date.today().isoformat()}",
        "",
        "---",
        "",
        "## Directory structure",
        "",
        "```",
        *tree,
        "```",
        "",
        "## Directory stats",
        "",
        f"- **Top-level directories**: {len(dirs)}",
        f"- **Markdown files under docs/**: {total_md}",
        "",
        "| Directory | Files | Description |",
        "|---|---|---|",
        *rows,
        "",
        "## Key entry points",
        "",
        *[f"- [{label}]({t})" for label, t in ENTRY_POINTS if (docs / t).exists()],
        "",
        *_referenced_by(docs, _inbound_graph(docs)),
        "---",
        "",
        "*Generated by `scripts/docs/gen_master_index.py`. Do not edit by hand —",
        "re-run the generator instead. Directory descriptions live in that script.*",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    docs = Path(__file__).resolve().parents[2] / "docs"
    target = docs / "MASTER_INDEX.md"
    content = render(docs)

    if "--check" in sys.argv:
        current = target.read_text() if target.exists() else ""

        # Ignore the date line so a stale-by-a-day stamp is not a CI failure.
        def strip(t):
            return [line for line in t.splitlines() if not line.startswith("**Last Updated**")]

        if strip(current) != strip(content):
            print("MASTER_INDEX.md is out of date. Run: python3 scripts/docs/gen_master_index.py")
            return 1
        print("MASTER_INDEX.md is up to date.")
        return 0

    target.write_text(content)
    missing = [d.name for d in docs.iterdir() if d.is_dir() and d.name not in DESCRIPTIONS]
    print(f"Wrote {target}")
    if missing:
        print(f"NOTE: no description for: {', '.join(sorted(missing))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
