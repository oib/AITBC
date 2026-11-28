"""HUB-DOCS-1 / HUB-CONTENT-1 (#3120) — no placeholder domains in published site files.

``website/`` is served verbatim by nginx on the hub. Its committed absolute
URLs carry the canonical public domain (``hub.aitbc.bubuit.net`` — the same
value the external website renderer uses as ``DEFAULT_DOMAIN``), and the
operator contact is the real ``CONTACT_EMAIL`` default. A fleet-coordinate
scrub once rewrote those to ``hub.example.net`` / ``operator-contact@example.net``
and the placeholders leaked onto the live site (``/llms.txt`` shipped nine
``hub.example.net`` URLs, ``/messages.html`` shipped the placeholder mailbox).

These pins fail if a documentation-reserved domain (``example.*``), a
loopback/placeholder host, or a ``.invalid`` address reappears in a URL or
e-mail address inside any served artifact. Bare RFC 2606 *examples* that are
not URLs — e.g. the ``placeholder="e.g. follower-1.example.com"`` hint on the
join form — are out of scope on purpose.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "website"

CANONICAL_DOMAIN = "hub.aitbc.bubuit.net"

# Files under website/ that nginx does not serve as site artifacts.
NOT_SERVED = {
    "README.md",
    "package.json",
    "package-lock.json",
    "jest.config.cjs",
}
SERVED_SUFFIXES = {".html", ".js", ".css", ".txt", ".xml", ".json", ".jsonld", ".svg"}

# A URL whose host is a documentation/loopback/invalid placeholder.
PLACEHOLDER_URL = re.compile(
    r"(?:https?:)?//[^\s\"'<>)\]]*"
    r"(?:example\.(?:com|net|org|edu)|localhost|127\.0\.0\.1|0\.0\.0\.0|[^\s\"'<>)\]/]*\.invalid)",
    re.IGNORECASE,
)
# A mailto: or bare address on a documentation/invalid domain.
PLACEHOLDER_EMAIL = re.compile(
    r"(?:mailto:)?[^\s\"'<>)\]]*@[^\s\"'<>)\]]*"
    r"(?:example\.(?:com|net|org|edu)|\.invalid)\b",
    re.IGNORECASE,
)


def _served_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(WEB_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(WEB_DIR)
        if rel.parts[0] == "tests":
            continue
        if path.name in NOT_SERVED:
            continue
        if path.suffix.lower() not in SERVED_SUFFIXES:
            continue
        files.append(path)
    return files


def test_served_files_exist() -> None:
    assert _served_files(), "website/ served-artifact scan found no files"


def test_no_placeholder_domain_in_served_urls() -> None:
    hits: list[str] = []
    for path in _served_files():
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            for match in PLACEHOLDER_URL.finditer(line):
                rel = path.relative_to(REPO_ROOT)
                hits.append(f"{rel}:{number}: {match.group(0)}  --  {line.strip()[:110]}")
    assert not hits, (
        "served website artifact carries a placeholder host in a URL; use the "
        "canonical domain (or a deployment-rendered token):\n  " + "\n  ".join(hits)
    )


def test_no_placeholder_domain_in_served_emails() -> None:
    hits: list[str] = []
    for path in _served_files():
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            for match in PLACEHOLDER_EMAIL.finditer(line):
                rel = path.relative_to(REPO_ROOT)
                hits.append(f"{rel}:{number}: {match.group(0)}  --  {line.strip()[:110]}")
    assert not hits, (
        "served website artifact carries a placeholder e-mail address; use the "
        "real CONTACT_EMAIL default:\n  " + "\n  ".join(hits)
    )


def test_llms_txt_urls_use_canonical_domain() -> None:
    """llms.txt advertises the hub's APIs/pages on the canonical public domain.

    External links (e.g. the GitHub repository) are exempt; every URL that
    points at the hub itself must use ``https://hub.aitbc.bubuit.net`` —
    agent discovery fetches these verbatim.
    """
    text = (WEB_DIR / "llms.txt").read_text(encoding="utf-8")
    urls = re.findall(r"https://[^\s)\]]+", text)
    assert urls, "llms.txt should advertise absolute API/page URLs"
    hub_urls = [u for u in urls if CANONICAL_DOMAIN not in u and "github.com" not in u]
    assert not hub_urls, f"llms.txt hub URLs must use https://{CANONICAL_DOMAIN}:\n  " + "\n  ".join(hub_urls)
    canonical = [u for u in urls if u.startswith(f"https://{CANONICAL_DOMAIN}/")]
    assert len(canonical) >= 9, (
        f"expected the OpenAPI specs and page links on https://{CANONICAL_DOMAIN}, found {len(canonical)}"
    )
