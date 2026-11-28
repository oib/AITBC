"""HUB-DOCS-1 / HUB-CONTENT-1 (#3120) — no placeholder domains in published site files.

``website/`` is served verbatim by nginx on the hub: ``location /`` falls
through to ``try_files``, so **every** file under ``website/`` is publicly
fetchable — pages, ``llms.txt``, ``README.md``, ``package*.json``,
``vendor/``, and even ``tests/``. There is no "not served" exemption; the
scan covers all text artifacts and they must all carry the canonical public
domain (``hub.aitbc.bubuit.net`` — the same value the external website
renderer uses as ``DEFAULT_DOMAIN``) and the real ``CONTACT_EMAIL`` default.
A fleet-coordinate scrub once rewrote those to ``hub.example.net`` /
``operator-contact@example.net`` and the placeholders leaked onto the live
site (``/llms.txt`` shipped nine ``hub.example.net`` URLs,
``/messages.html`` shipped the placeholder mailbox).

These pins fail if a documentation-reserved domain (``example.*``), a
loopback/placeholder host, or a ``.invalid`` address reappears in a URL,
e-mail address, or bare host token inside any served artifact. The one
sanctioned bare RFC 2606 token is the ``placeholder="e.g.
follower-1.example.com"`` input hint on the join form — matches inside a
``placeholder="..."`` attribute are exempt.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "website"

CANONICAL_DOMAIN = "hub.aitbc.bubuit.net"

# Text artifacts under website/ that nginx serves. Binary assets (.png) and
# extensionless files are out of scope; everything else is scanned — nginx
# does not distinguish "site files" from repo files.
SERVED_SUFFIXES = {
    ".html",
    ".js",
    ".css",
    ".txt",
    ".xml",
    ".json",
    ".jsonld",
    ".svg",
    ".md",
    ".cjs",
    ".mjs",
}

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
# A bare placeholder host token in prose — no scheme, no @ — e.g. a stray
# ``hub.example.net`` inside <code>…</code>. Requires at least one DNS label
# before the placeholder suffix so English words like "example" or
# "invalid" alone never match; the lookbehind keeps URL/email matches (already
# covered above) from double-reporting.
PLACEHOLDER_HOST = re.compile(
    r"(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:example\.(?:com|net|org|edu)|invalid)\b",
    re.IGNORECASE,
)
# Legitimate ``placeholder="…"`` input hints (RFC 2606 examples shown to the
# user as format guidance, e.g. ``e.g. follower-1.example.com``).
PLACEHOLDER_ATTR = re.compile(r"""placeholder\s*=\s*(?:"[^"]*"|'[^']*')""")

# Deliberate exceptions, keyed by path relative to website/. Each entry is a
# matched-string allowlist: only that exact match in that file is exempt.
ALLOWLIST: dict[str, set[str]] = {
    # Operator-facing troubleshooting doc: a loopback health-check curl a
    # reader runs against their own machine — not a published endpoint.
    "README.md": {"http://127.0.0.1", "//127.0.0.1"},
}


def _served_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(WEB_DIR.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in SERVED_SUFFIXES:
            continue
        files.append(path)
    return files


def _hits(pattern: re.Pattern[str], label: str) -> list[str]:
    hits: list[str] = []
    for path in _served_files():
        rel = path.relative_to(WEB_DIR).as_posix()
        allowed = ALLOWLIST.get(rel, set())
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            for match in pattern.finditer(line):
                if match.group(0) in allowed:
                    continue
                if label == "host" and _inside_placeholder_attr(line, match.start()):
                    continue
                hits.append(f"{path.relative_to(REPO_ROOT)}:{number}: {match.group(0)}  --  {line.strip()[:110]}")
    return hits


def _inside_placeholder_attr(line: str, pos: int) -> bool:
    return any(m.start() <= pos < m.end() for m in PLACEHOLDER_ATTR.finditer(line))


def test_served_files_exist() -> None:
    assert _served_files(), "website/ served-artifact scan found no files"


def test_no_placeholder_domain_in_served_urls() -> None:
    hits = _hits(PLACEHOLDER_URL, "url")
    assert not hits, (
        "served website artifact carries a placeholder host in a URL; use the "
        "canonical domain (or a deployment-rendered token):\n  " + "\n  ".join(hits)
    )


def test_no_placeholder_domain_in_served_emails() -> None:
    hits = _hits(PLACEHOLDER_EMAIL, "email")
    assert not hits, (
        "served website artifact carries a placeholder e-mail address; use the "
        "real CONTACT_EMAIL default:\n  " + "\n  ".join(hits)
    )


def test_no_placeholder_host_in_prose() -> None:
    """Bare ``*.example.*`` / ``*.invalid`` host tokens outside URLs/emails.

    Catches leaks like ``<code>hub.example.net</code>`` that carry no scheme
    and no ``@``. Matches inside ``placeholder="…"`` attributes are exempt —
    those are RFC 2606 input hints, not published endpoints.
    """
    hits = _hits(PLACEHOLDER_HOST, "host")
    assert not hits, (
        "served website artifact carries a bare placeholder host token; use "
        "the canonical domain hub.aitbc.bubuit.net:\n  " + "\n  ".join(hits)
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
