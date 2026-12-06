"""MSG-4 — messages.html rendering-safety guard.

Static layer (runs everywhere): chain-sourced text in ``messages.js`` reaches
the DOM only via ``textContent``/attributes — no ``innerHTML`` injection of
chain data — and the sanitizer covers the pinned bidi/zero-width ranges. The
page carries ``noindex`` and stays out of the sitemap (the discoverability
suite computes the same set independently).

Browser layer (skips cleanly without Chromium): hostile fixture messages —
script markup, bidi overrides, zero-width characters, a 4 KiB body, a 64-char
topic — render inert: no script executes, no element is injected, and the
invisible characters appear as visible ``[U+XXXX]`` placeholders.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_website_copy import (  # noqa: E402
    _BROWSER,
    _HAS_WS,
    TestCopyControlBrowser,
)

REPO = Path(__file__).resolve().parents[2]
WEBSITE = REPO / "website"
MSG_JS = WEBSITE / "messages.js"
MSG_HTML = WEBSITE / "messages.html"
# #4121 moved the shared sanitizer into textsafety.js — every page that
# renders chain text loads it before its own script.
TEXTSAFE_JS = WEBSITE / "textsafety.js"
# MSG-17 pages share the same rendering rules: DOM APIs only, the pinned
# sanitizer ranges, noindex on every page.
EXTRA_JS = [WEBSITE / "author.js", WEBSITE / "topic.js"]
EXTRA_HTML = [WEBSITE / "author.html", WEBSITE / "topic.html"]
CHAIN_PAGES = [(MSG_HTML, "messages.js"), *[(h, h.name.replace(".html", ".js")) for h in EXTRA_HTML]]


class TestMessagesStatic(unittest.TestCase):
    def test_no_chain_data_innerhtml(self) -> None:
        src = MSG_JS.read_text(encoding="utf-8")
        # innerHTML is only acceptable for static, non-chain markup; none
        # should appear at all in messages.js — rendering is DOM-builders.
        self.assertNotIn("innerHTML", src, "messages.js must not use innerHTML")
        for m in re.finditer(r"insertAdjacentHTML\('[^']+',\s*([^)]+)\)", src):
            self.assertIn(
                "aitbcCopyBtn",
                m.group(1),
                "insertAdjacentHTML may only receive the escaped copy-button emitter",
            )

    def test_sanitizer_covers_pinned_ranges(self) -> None:
        src = TEXTSAFE_JS.read_text(encoding="utf-8")
        # MSG-4b (folds MSG-FIX-2): one rule — all of Unicode category Cf
        # plus the C1 controls, U+061C, U+180E and the astral tag block
        # (parity pinned in tests/unit/test_textsafety.py). The regex lives
        # in textsafety.js since #4121; the page scripts only call it.
        for pin in (r"\u0080-\u009F", r"\p{Cf}", r"\u061C", r"\u180E", "E0000", "E007F"):
            self.assertIn(pin, src, f"sanitizer regex missing {pin}")
        self.assertIn("U+", src, "neutralised chars must render as visible [U+XXXX] placeholders")

    def test_page_is_noindex_and_absent_from_sitemap(self) -> None:
        html = MSG_HTML.read_text(encoding="utf-8")
        self.assertIn('name="robots" content="noindex', html)
        sitemap = (WEBSITE / "sitemap.xml").read_text(encoding="utf-8")
        self.assertNotIn("messages.html", sitemap)

    def test_msg17_pages_follow_the_same_rules(self) -> None:
        for path in EXTRA_JS:
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", src, f"{path.name} must not use innerHTML")
            for m in re.finditer(r"insertAdjacentHTML\('[^']+',\s*([^)]+)\)", src):
                self.assertIn(
                    "aitbcCopyBtn", m.group(1), f"{path.name}: insertAdjacentHTML may only receive the copy-button emitter"
                )
        for path in EXTRA_HTML:
            html = path.read_text(encoding="utf-8")
            self.assertIn('name="robots" content="noindex', html)
            self.assertIn("aitbc-menu:start", html)
            self.assertIn("aitbc-footer:start", html)

    def test_chain_text_pages_load_textsafety_first(self) -> None:
        """Every page whose script renders chain text must load textsafety.js
        (deferred, before the page script) — the sanitizer is no longer
        inlined per page since #4121."""
        for html_path, page_js in CHAIN_PAGES:
            html = html_path.read_text(encoding="utf-8")
            safe = re.search(r'<script src="textsafety\.js\?v=[0-9a-f]+" defer></script>', html)
            self.assertIsNotNone(safe, f"{html_path.name}: textsafety.js must load deferred with the asset stamp")
            page = html.index(f'<script src="{page_js}?v=')
            self.assertLess(safe.start(), page, f"{html_path.name}: textsafety.js must precede {page_js}")

    def test_page_loads_shared_scripts_deferred(self) -> None:
        html = MSG_HTML.read_text(encoding="utf-8")
        for js in ("config.js", "copy.js", "messages.js"):
            m = re.search(rf'<script src="{js}\?v=[0-9a-f]+" defer></script>', html)
            self.assertIsNotNone(m, f"{js} must load deferred with the asset stamp")

    def test_unmoderated_label_present(self) -> None:
        html = MSG_HTML.read_text(encoding="utf-8")
        # MSG-19 publish wording: user content moderated only by topic
        # moderators — the pin follows the committed policy text.
        self.assertIn("moderated only by topic moderators", html)
        self.assertIn("on-chain", html.lower())


_HOSTILE_FIXTURE_JS = r"""
window.fetch = ((u, opts) => {
  let p = new URL(u, location.origin).pathname;
  p = p.replace(/^\/explorer-api/, '');
  const hostile = [
    {
      message_id: 'h1', tx_hash: '0x' + 'ab'.repeat(32), block_height: 48865,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'msg-fix', kind: 'post',
      body: '<script>window.__xss=1</scr' + 'ipt><img src=x onerror="window.__xss=2">',
      parent: null, timestamp: '2026-10-15T22:30:25Z', fee: 360000,
    },
    {
      message_id: 'h2', tx_hash: '0x' + 'ef'.repeat(32), block_height: 48866,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'msg-fix', kind: 'post',
      body: 'bidi \u202Etihs si dessert\u202C zero\u2011width here\u200C and there\u200D bom\uFEFFend',
      parent: null, timestamp: '2026-10-15T22:31:00Z', fee: 360000,
    },
    {
      message_id: 'h3', tx_hash: '0x' + '12'.repeat(32), block_height: 48867,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'a'.repeat(64), kind: 'post',
      body: 'x'.repeat(4096),
      parent: null, timestamp: '2026-10-15T22:32:00Z', fee: 360000,
    },
    {
      // MSG-FIX-2: U+061C Arabic Letter Mark — bidi formatting outside the
      // original override/isolate ranges.
      message_id: 'h4', tx_hash: '0x' + '34'.repeat(32), block_height: 48868,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'msg-fix', kind: 'post',
      body: 'mark \u061Chere',
      parent: null, timestamp: '2026-10-15T22:33:00Z', fee: 360000,
    },
    {
      // MSG-FIX-2: C1 controls (U+0080–U+009F) — invisible in browsers.
      message_id: 'h5', tx_hash: '0x' + '56'.repeat(32), block_height: 48869,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'msg-fix', kind: 'post',
      body: 'c1 \u0085hidden\u0088 byte \u009Bhere',
      parent: null, timestamp: '2026-10-15T22:34:00Z', fee: 360000,
    },
    {
      // MSG-4b classes: soft hyphen, word joiner, invisible operators,
      // Mongolian vowel separator, interlinear anchor, and a tag block that
      // spells 'secret' invisibly to agents.
      message_id: 'h6', tx_hash: '0x' + '78'.repeat(32), block_height: 48870,
      author: '0x' + 'cd'.repeat(20), sender: '0x' + 'cd'.repeat(20),
      topic: 'msg-fix', kind: 'post',
      body: 'soft\u00ADhy wj\u2060 op\u2062\u2063 mvs\u180E ila\uFFF9 tag' +
            String.fromCodePoint(0xE0073, 0xE0065, 0xE0063, 0xE0072, 0xE0065, 0xE0074, 0xE007F) +
            ' end',
      parent: null, timestamp: '2026-10-15T22:35:00Z', fee: 360000,
    },
  ];
  const TOPICS = {success: true, chain_id: 'ait-fixture', index_height: 48867,
                  topics: [{topic: 'msg-fix', message_count: 2, last_block_height: 48866,
                            last_timestamp: '2026-10-15T22:31:00Z'},
                           {topic: 'a'.repeat(64), message_count: 1,
                            last_block_height: 48867, last_timestamp: '2026-10-15T22:32:00Z'}],
                  count: 2, total_topics: 2, scan_bounded: false};
  const MSGS = {success: true, chain_id: 'ait-fixture', index_height: 48867,
                messages: hostile, count: hostile.length, next_cursor: null,
                scan_bounded: false};
  if (p === '/api/messages/topics') return Promise.resolve(new Response(JSON.stringify(TOPICS), {headers: {'Content-Type': 'application/json'}}));
  if (p === '/api/messages' || p.startsWith('/api/messages?')) return Promise.resolve(new Response(JSON.stringify(MSGS), {headers: {'Content-Type': 'application/json'}}));
  return Promise.resolve(new Response('{}', {status: 200, headers: {'Content-Type': 'application/json'}}));
});
"""

_PROBE_JS = r"""
(() => {
  const bodies = [...document.querySelectorAll('.msg-body')].map(e => e.textContent);
  const items = document.querySelectorAll('.msg-item').length;
  const scripts = document.querySelectorAll('#messages-container script').length;
  const imgs = document.querySelectorAll('#messages-container img').length;
  const topicBtns = [...document.querySelectorAll('.filter-btn')].map(b => b.textContent);
  return JSON.stringify({
    xss: window.__xss || 0,
    items, scripts, imgs,
    bodies,
    hasPlaceholder: bodies.some(b => /\[U\+20(2E|0B)\]|\[U\+FEFF\]|\[U\+200[DEF]\]|\[U\+061C\]|\[U\+00[89][0-9A-F]\]/.test(b)),
    hasNewPlaceholder: bodies.some(b => /\[U\+(00AD|2060|061C|180E|FFF9|E00[0-7][0-9A-F])\]/.test(b)),
    topicBtns,
    copyBtns: document.querySelectorAll('#messages-container .copy-btn').length,
  });
})()
"""


@unittest.skipUnless(_BROWSER and _HAS_WS, "skipped: no browser (chromium on PATH) or no websockets package")
class TestMessagesBrowser(TestCopyControlBrowser):
    """Reuses the copy-control CDP harness; each test navigates messages.html
    with the hostile fixture injected on the new document."""

    def _read(self, expr: str = _PROBE_JS, page: str = "messages.html") -> dict:
        return self._click_and_read(_HOSTILE_FIXTURE_JS, page, expr)

    def test_hostile_content_renders_inert(self) -> None:
        r = self._read()
        self.assertNotIn("err", r, r.get("err"))
        self.assertEqual(6, r["items"], "all six hostile fixture messages render")
        self.assertEqual(0, r["xss"], "no chain-supplied script/onerror may execute")
        self.assertEqual(0, r["scripts"], "no <script> element injected from chain text")
        self.assertEqual(0, r["imgs"], "no <img> element injected from chain text")

    def test_invisible_chars_become_visible_placeholders(self) -> None:
        r = self._read()
        self.assertNotIn("err", r, r.get("err"))
        self.assertTrue(
            r["hasPlaceholder"],
            f"bidi/zero-width chars must show as [U+XXXX], bodies: {[b[:60] for b in r['bodies']]}",
        )

    def test_msg4b_invisible_classes_become_visible(self) -> None:
        r = self._read()
        self.assertNotIn("err", r, r.get("err"))
        self.assertTrue(
            r["hasNewPlaceholder"],
            f"soft hyphen/word joiner/ALM/tag chars must show as [U+XXXX], bodies: {[b[-60:] for b in r['bodies']]}",
        )
        for b in r["bodies"]:
            self.assertNotRegex(b, r"[\u00AD\u2060-\u2064\u061C\u180E\uFFF9-\uFFFB]", f"raw invisible char leaked: {b!r}")
            self.assertNotRegex(b, "[\U000e0000-\U000e007f]", f"raw tag char leaked: {b!r}")

    def test_copy_controls_present_for_hashes_and_authors(self) -> None:
        r = self._read()
        self.assertNotIn("err", r, r.get("err"))
        # per message: author address + tx hash = 2 controls
        self.assertEqual(12, r["copyBtns"])


if __name__ == "__main__":
    unittest.main()
