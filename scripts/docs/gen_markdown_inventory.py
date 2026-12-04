#!/usr/bin/env python3
"""Generate the repo-wide Markdown inventory used by DOCS-MD-RENEWAL-1.

The inventory is a JSON Lines artifact at ``docs/audit/markdown-inventory.jsonl``:
one object per tracked Markdown-like file (``*.md`` plus the Markdown-formatted
release ``*.log`` files). It is deliberately mechanical. It does not prove that a
file is correct; it gives the later full-read passes a stable census, lifecycle
class, review bucket, quality markers, link context, and relocation-review flags.

Important distinctions:

- machine-owned generated files are classified even when they have no marker
  (for example ``docs/MASTER_INDEX.md`` and the curated CLI README surfaces);
- ``docs/releases/`` and ``docs/archive/`` are history classes, not active docs;
- non-``docs/`` README/template files are source-adjacent until read against
  the code they sit beside;
- relocation flags are only candidates. They mean "review for a move to the
  private aitbc-ops repo or the IDE workspace", never an automatic move.

Usage:
    python3 scripts/docs/gen_markdown_inventory.py           # rewrite artifact
    python3 scripts/docs/gen_markdown_inventory.py --check   # exit 1 if stale
    python3 scripts/docs/gen_markdown_inventory.py --summary # print counts only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "audit" / "markdown-inventory.jsonl"
TRACKED_PATTERNS = ("*.md", "*.log")

# Machine-owned outputs. Several are generated without carrying a generated-by
# marker in the output file itself, so path knowledge is more reliable than a
# text heuristic. `generated-curated` means the generator rewrites structure
# while preserving curated copy; edit the generator/input, not the output
# casually.
GENERATED_BY = {
    "docs/MASTER_INDEX.md": ("scripts/docs/gen_master_index.py", "generated-curated"),
    "docs/reference/all-routes.md": ("scripts/docs/gen_all_routes.py", "generated"),
    "docs/reference/cli-rpc-route-map.md": ("scripts/docs/gen_doc_mesh.py", "generated"),
    "docs/reference/mcp-tool-inventory.md": ("scripts/dev/gen_mcp_tool_inventory.py", "generated"),
    "docs/reference/record-types.md": ("scripts/docs/gen_doc_mesh.py", "generated"),
    "docs/testing/record-type-test-map.md": ("scripts/docs/gen_doc_mesh.py", "generated"),
    "scripts/ci/c901-watch-list.md": ("scripts/ci/render-c901-watch-list.py", "generated"),
    "cli/README.md": ("scripts/generate_cli_docs.py", "generated-curated"),
    "cli/CLI_USAGE_GUIDE.md": ("scripts/generate_cli_docs.py", "generated-curated"),
}

MARKER_PATTERNS = {
    "legacy": re.compile(r"\blegacy\b", re.I),
    "deprecated": re.compile(r"\bdeprecated\b", re.I),
    "placeholder": re.compile(r"\bplaceholder\b", re.I),
    "todo-fixme": re.compile(r"\b(?:TODO|FIXME)\b"),
    "not-implemented": re.compile(r"not implemented|not yet implemented|unimplemented", re.I),
    "planned": re.compile(r"\bplanned\b", re.I),
    "stub": re.compile(r"\bstub\b|skeleton", re.I),
    "draft": re.compile(r"\bdraft\b", re.I),
    "historical": re.compile(r"\bhistorical\b", re.I),
    "superseded": re.compile(r"\bsuperseded\b", re.I),
    "old-port": re.compile(r"(?<![\d:])(?:8000|8001|8003|8015|9000|9001)(?!\d)"),
    "placeholder-url": re.compile(r"forum\.aitbc|support\.aitbc|aitbc\.io|example\.com", re.I),
    "vscode-remote": re.compile(r"vscode-remote://", re.I),
}

# Relocation heuristics. They deliberately over-flag: a true positive means a
# later full-read pass must decide whether the file/snippet belongs in the
# public product repo, private aitbc-ops, or the IDE workspace. False positives
# are cheap; missed operator-only material is not.
RELOCATION_PATTERNS = {
    "ops": {
        "ops-repo-or-fleet-tooling": re.compile(r"scripts/ops/|deploy-rules\.sh|prometheus-watch", re.I),
        "host-or-ssh-topology": re.compile(
            r"\bnode[0-2]\b|\bhub1\b|hub\.aitbc|hub1\.aitbc|ssh\s+(?:hub1?|node[0-2])\b|10\.1\.223\.|10\.177\.|192\.168\.100\."
        ),
        "private-hostname": re.compile(r"gitea\.bubuit\.net|hub1\.aitbc|node[0-2]\.aitbc", re.I),
        "alerting-monitoring": re.compile(r"alerts\.log|fleet alert", re.I),
    },
    "workspace": {
        "workspace-material": re.compile(r"~/windsurf/aitbc|/home/oib/windsurf/aitbc|scratch/|credentials/", re.I),
        "workspace-topology-or-wallet-file": re.compile(r"TOPOLOGY/|WALLETS\.md"),
        "wallet-key-custody": re.compile(r"payout wallet|payout account|wallet backup|key custody", re.I),
        "lane-ledger-material": re.compile(
            r"Coder:\s*[A-E]\b|Validator:|state/needs-verify|state/working|tea api|Gitea-native", re.I
        ),
    },
}

ENTRY_DIRS = {"getting-started", "reference", "cli"}
OPS_DIRS = {"ops", "deployment", "security", "infrastructure", "troubleshooting"}
SERVICE_DIRS = {
    "apps",
    "agent",
    "agent-coordinator",
    "agent-sdk",
    "api",
    "blockchain",
    "contracts",
    "governance",
    "market",
    "mining",
    "account-abstraction",
}
ARCH_DEV_DIRS = {
    "architecture",
    "design",
    "development",
    "developer",
    "decisions",
    "testing",
    "ci-cd",
    "database",
    "policy",
    "ui",
    "web",
}
META_DIRS = {"meta", "audit"}


LIFECYCLE_GROUPS = {
    "generated": "generated-surfaces",
    "release-history": "history-release",
    "archive-historical": "history-archive",
    "scenario-corpus": "feature-scenario",
    "source-adjacent": "source-adjacent",
}
ACTIVE_TOPIC_GROUPS: dict[str, str] = {}
for group, topics in {
    "meta-standards": META_DIRS,
    "entry-navigation": ENTRY_DIRS,
    "operator-current": OPS_DIRS,
    "service-domain": SERVICE_DIRS,
    "architecture-dev": ARCH_DEV_DIRS,
    "feature-scenario": {"features"},
}.items():
    for topic in topics:
        ACTIVE_TOPIC_GROUPS[topic] = group

LAST_UPDATED = re.compile(
    r"Last\s+Updated\s*:?\s*\*{0,2}\s*(?:</?[^>]+>\s*)?[:\-]?\s*"
    r"([A-Z][a-z]+\s+\d{1,2},\s+\d{4}|\d{4}-\d{2}-\d{2})",
    re.I,
)
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
FENCE = re.compile(r"^(```|~~~)")
INLINE_CODE = re.compile(r"`[^`\n]*`")
INLINE_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)")
REF_USE = re.compile(r"\[[^\]]*\]\[([^\]]+)\]")
REF_DEF = re.compile(r"^\s*\[([^\]]+)\]:\s*(\S+)", re.M)
HTML_LINK = re.compile(r"""<a\s+[^>]*href=["']([^"']+)["']""")
GENERATED_COMMENT = re.compile(r"generated by\s+(scripts/[A-Za-z0-9_./-]+)", re.I)
EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "#")


def tracked_markdown_files() -> list[str]:
    out = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *TRACKED_PATTERNS], cwd=ROOT, text=True
    )
    # `.log` is opt-in only for the Markdown-formatted release corpus. Other
    # future operational logs must not accidentally become documentation rows.
    return sorted(
        path
        for path in out.splitlines()
        if path.endswith(".md") or (path.endswith(".log") and path.startswith("docs/releases/"))
    )


def generated_role(path: str, text: str) -> tuple[str | None, str]:
    """(generator, machine role): generated, generated-curated, or manual."""
    if path.startswith("docs/cli/commands/"):
        return "scripts/docs/gen_cli_command_docs.py", "generated"
    if path in GENERATED_BY:
        return GENERATED_BY[path]
    marker = GENERATED_COMMENT.search(text[:1200])
    if marker and "do not edit" in text[:1200].lower():
        return marker.group(1), "generated"
    return None, "manual"


def lifecycle_class(path: str, machine_role: str) -> str:
    if machine_role != "manual":
        return "generated"
    if path.startswith("docs/releases/"):
        return "release-history"
    if path.startswith("docs/archive/"):
        return "archive-historical"
    if path.startswith("docs/scenarios/"):
        return "scenario-corpus"
    if not path.startswith("docs/"):
        return "source-adjacent"
    return "active-curated"


def topic_for(path: str) -> str:
    parts = path.split("/")
    if path.startswith("docs/"):
        return parts[1] if len(parts) > 2 else "(docs-root)"
    if len(parts) > 1:
        return "/".join(parts[:2]) if parts[0] in {"apps", "scripts", "packages", "docs"} else parts[0]
    return "(repo-root)"


def review_group(path: str, lifecycle: str) -> str:
    if lifecycle in LIFECYCLE_GROUPS:
        return LIFECYCLE_GROUPS[lifecycle]
    topic = topic_for(path)
    if topic == "(docs-root)":
        return "entry-navigation"
    return ACTIVE_TOPIC_GROUPS.get(topic, "misc")


def initial_action(lifecycle: str, machine_role: str) -> str:
    if machine_role != "manual":
        return "regenerate-or-edit-generator"
    if lifecycle == "release-history":
        return "freeze-or-index-only"
    if lifecycle == "archive-historical":
        return "triage-archive-or-delete-active-duplicate"
    if lifecycle == "scenario-corpus":
        return "manual-review-with-live-evidence"
    if lifecycle == "source-adjacent":
        return "manual-review-against-code-and-placement"
    return "manual-review"


def routing_confidence(lifecycle: str, machine_role: str) -> str:
    """Confidence in the mechanical first-pass route, not in content truth."""
    if machine_role != "manual" or lifecycle == "release-history":
        return "high"
    if lifecycle == "active-curated":
        return "low"
    return "medium"


def review_mode(lifecycle: str) -> str:
    if lifecycle == "generated":
        return "generator-and-output-review"
    if lifecycle == "release-history":
        return "freeze-review"
    return "full-content-review"


def first_heading(text: str) -> str | None:
    for line in text.splitlines()[:120]:
        m = HEADING.match(line)
        if m:
            return m.group(1).strip()
    return None


def last_updated(text: str) -> str | None:
    m = LAST_UPDATED.search(text[:6000])
    return m.group(1) if m else None


def markers(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, pattern in MARKER_PATTERNS.items():
        count = len(pattern.findall(text))
        if count:
            counts[name] = count
    return counts


def without_fences_and_inline_code(text: str) -> str:
    out: list[str] = []
    fenced = False
    for line in text.splitlines():
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return INLINE_CODE.sub("", "\n".join(out))


def markdown_link_targets(text: str) -> list[str]:
    body = without_fences_and_inline_code(text)
    refs = {key.lower(): value for key, value in REF_DEF.findall(body)}
    targets = [m.group(1) for m in INLINE_LINK.finditer(body)]
    targets += [refs[m.group(1).lower()] for m in REF_USE.finditer(body) if m.group(1).lower() in refs]
    targets += HTML_LINK.findall(body)
    return targets


def resolve_markdown_target(source_rel: str, target: str, tracked: set[str]) -> str | None:
    """Resolve a Markdown target against the tracked-file set without stat().

    The inventory only counts links that resolve to tracked Markdown-like files,
    so path normalization plus set membership is enough and avoids thousands of
    filesystem syscalls (the first implementation took about a minute).
    """
    if not target or target.startswith(EXTERNAL_PREFIXES) or "://" in target:
        return None
    target = target.split("#", 1)[0].split("?", 1)[0].strip()
    if not target or target.startswith("/"):
        return None
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source_rel), target))
    if resolved == "." or resolved == ".." or resolved.startswith("../"):
        return None
    if resolved in tracked:
        return resolved
    readme = posixpath.join(resolved, "README.md")
    if readme in tracked:
        return readme
    return None


def relocation_review(text: str) -> dict[str, object]:
    hits: dict[str, dict[str, int]] = {}
    for destination, groups in RELOCATION_PATTERNS.items():
        for reason, pattern in groups.items():
            count = len(pattern.findall(text))
            if count:
                hits.setdefault(destination, {})[reason] = count
    candidates = sorted(hits)
    if candidates == ["ops"]:
        review = "aitbc-ops-candidate"
    elif candidates == ["workspace"]:
        review = "ide-workspace-candidate"
    elif candidates:
        review = "manual-placement-review"
    else:
        review = "none"
    return {"review": review, "candidates": candidates, "reasons": hits}


def build_inventory() -> tuple[list[dict[str, object]], dict[str, object]]:
    paths = tracked_markdown_files()
    texts: dict[str, str] = {}
    raw: dict[str, bytes] = {}
    for rel in paths:
        data = (ROOT / rel).read_bytes()
        raw[rel] = data
        texts[rel] = data.decode("utf-8", errors="replace")

    tracked = set(paths)
    roles = {rel: generated_role(rel, text) for rel, text in texts.items()}
    outbound: dict[str, set[str]] = {}
    inbound: dict[str, set[str]] = {rel: set() for rel in paths}
    inbound_manual: dict[str, set[str]] = {rel: set() for rel in paths}
    for rel, text in texts.items():
        targets: set[str] = set()
        for target in markdown_link_targets(text):
            dest = resolve_markdown_target(rel, target, tracked)
            if dest and dest != rel:
                targets.add(dest)
        outbound[rel] = targets
        for dest in targets:
            inbound[dest].add(rel)
            if roles[rel][1] == "manual":
                inbound_manual[dest].add(rel)

    basename_counts = Counter(rel.split("/")[-1].lower() for rel in paths)
    rows: list[dict[str, object]] = []
    for rel in paths:
        text = texts[rel]
        gen, machine = roles[rel]
        lifecycle = lifecycle_class(rel, machine)
        basename = rel.split("/")[-1].lower()
        row: dict[str, object] = {
            "path": rel,
            "extension": Path(rel).suffix,
            "bytes": len(raw[rel]),
            "lines": len(text.splitlines()),
            "content_sha256": hashlib.sha256(raw[rel]).hexdigest(),
            "first_heading": first_heading(text),
            "last_updated": last_updated(text),
            "lifecycle": lifecycle,
            "review_group": review_group(rel, lifecycle),
            "topic": topic_for(rel),
            "machine_role": machine,
            "generated_by": gen,
            "initial_action": initial_action(lifecycle, machine),
            "routing_confidence": routing_confidence(lifecycle, machine),
            "review_mode": review_mode(lifecycle),
            "inbound_markdown_files": len(inbound[rel]),
            "inbound_manual_markdown_files": len(inbound_manual[rel]),
            "outbound_markdown_files": len(outbound[rel]),
            "basename_duplicate_count": basename_counts[basename],
            "is_readme": basename == "readme.md",
            "markers": markers(text),
            "relocation": relocation_review(text),
        }
        rows.append(row)

    summary = {
        "files": len(rows),
        "lines": sum(int(r["lines"]) for r in rows),
        "bytes": sum(int(r["bytes"]) for r in rows),
        "by_extension": dict(sorted(Counter(str(r["extension"]) for r in rows).items())),
        "by_lifecycle": dict(sorted(Counter(str(r["lifecycle"]) for r in rows).items())),
        "by_review_group": dict(sorted(Counter(str(r["review_group"]) for r in rows).items())),
        "relocation_review": dict(sorted(Counter(str((r["relocation"] or {}).get("review")) for r in rows).items())),
    }
    return rows, summary


def compact_row(row: dict[str, object]) -> dict[str, object]:
    """Drop redundant zero/null/default fields so the artifact stays diffable.

    The schema defines these as optional. In particular, absent relocation data
    means ``review=none`` with no candidates; absent marker data means no hits;
    absent link counts mean zero. This keeps the checked-in artifact below the
    repo's added-large-file ratchet without losing information.
    """
    compact = dict(row)
    for key in ("generated_by", "first_heading", "last_updated"):
        if compact.get(key) is None:
            compact.pop(key, None)
    for key in ("inbound_markdown_files", "inbound_manual_markdown_files", "outbound_markdown_files"):
        if compact.get(key) == 0:
            compact.pop(key, None)
    if compact.get("basename_duplicate_count") == 1:
        compact.pop("basename_duplicate_count", None)
    if compact.get("is_readme") is False:
        compact.pop("is_readme", None)
    if compact.get("markers") == {}:
        compact.pop("markers", None)
    relocation = compact.get("relocation")
    if isinstance(relocation, dict) and relocation.get("review") == "none":
        compact.pop("relocation", None)
    return compact


def render(rows: list[dict[str, object]]) -> str:
    return "".join(json.dumps(compact_row(row), sort_keys=True, separators=(",", ":")) + "\n" for row in rows)


def print_summary(summary: dict[str, object]) -> None:
    print(f"markdown inventory: {summary['files']} files, {summary['lines']} lines, {summary['bytes']} bytes")
    print("extensions:")
    for key, value in summary["by_extension"].items():
        print(f"  {key}: {value}")
    print("lifecycle:")
    for key, value in summary["by_lifecycle"].items():
        print(f"  {key}: {value}")
    print("review groups:")
    for key, value in summary["by_review_group"].items():
        print(f"  {key}: {value}")
    print("relocation review:")
    for key, value in summary["relocation_review"].items():
        print(f"  {key}: {value}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="exit 1 when the checked-in artifact is stale")
    parser.add_argument("--summary", action="store_true", help="print summary without writing")
    args = parser.parse_args()

    rows, summary = build_inventory()
    content = render(rows)
    if args.summary or args.check:
        print_summary(summary)
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != content:
            print("markdown inventory is out of date. Run: python3 scripts/docs/gen_markdown_inventory.py")
            return 1
        print(f"markdown inventory is current: {OUT.relative_to(ROOT)}")
        return 0
    if not args.summary:
        OUT.write_text(content, encoding="utf-8")
        print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
