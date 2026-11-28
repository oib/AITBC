"""HUB2-FACTS-1 (#3128) — the landing-page network facts strip must not be
JS-only for non-JS consumers.

``website/index.html`` is served verbatim by nginx. The ``#facts-strip``
cells (``fact-node`` / ``fact-island`` / ``fact-height`` /
``fact-validators``) are filled by ``index.js`` fetching ``/rpc/network-info``
and ``/rpc/head`` — a crawler or non-JS agent that reads the served HTML saw
only ``…`` placeholders and a perpetual "Reading network facts…" title.

The fix follows the site's established convention (every other page carries
a ``<noscript>`` block naming its machine-readable sources): the strip now
embeds a ``<noscript>`` fallback that documents the live facts' JSON
equivalent — ``/rpc/network-info`` for node/island/validators and
``/rpc/head`` for height — so the served markup itself links the
machine-readable source. The JS live-update path is unchanged.

These pins fail if the fallback is removed, moved outside the strip, or
stops naming the endpoints/fields a non-JS reader needs.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "website"
INDEX_HTML = WEB_DIR / "index.html"


def _strip_html() -> str:
    """Raw served markup of the facts strip — what a non-JS client receives."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    start = html.index('id="facts-strip"')
    # The strip closes right before the shared status-strip block.
    end = html.index('id="sr-announcer"', start)
    return html[start:end]


def test_facts_strip_has_noscript_fallback() -> None:
    strip = _strip_html()
    assert "<noscript>" in strip, "facts strip has no <noscript> fallback — non-JS consumers see only '…' placeholders (#3128)"


def test_fallback_links_machine_readable_facts() -> None:
    strip = _strip_html()
    noscript = strip[strip.index("<noscript>") : strip.index("</noscript>")]
    # The documented machine-readable equivalent: discovery JSON carries
    # node/island/validators, /rpc/head carries the height.
    assert 'href="/rpc/network-info"' in noscript
    assert 'href="/rpc/head"' in noscript
    # Field names let an agent map the strip's labels onto the JSON keys.
    for field in ("p2p_node_id", "chain_id", "validators"):
        assert field in noscript, f"noscript fallback does not name JSON field {field}"


def test_static_title_is_not_a_perpetual_loading_lie() -> None:
    """Without JS the title must not claim facts are still being read."""
    strip = _strip_html()
    title = re.search(r'facts-strip-title">([^<]*)<', strip)
    assert title, "facts-strip-title element missing"
    assert "Reading" not in title.group(1), (
        "static title still says facts are being read — with JS disabled that state never resolves"
    )


def test_js_live_update_path_untouched() -> None:
    """The fallback is additive: index.js still owns the live strip."""
    js = (WEB_DIR / "index.js").read_text(encoding="utf-8")
    assert "function loadFacts()" in js
    assert "setInterval(loadFacts, 60000)" in js
    assert "'live': 'Live network facts'" in js
