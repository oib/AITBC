// Shared chain-text sanitizer (MSG-4b / MSG-FIX-3) — the single copy of the
// display rule for every page that renders chain-sourced text. Replaces
// bidi-override/isolate controls, zero-width and blank-rendering characters
// with a visible [U+XXXX] placeholder so the byte content stays inspectable.
// Mirrors aitbc/textsafety.py; parity pinned by tests/unit/test_textsafety.py.
// Load before any page script that calls sanitizeChainText().
(function () {
    'use strict';

    // MSG-4b (folds MSG-FIX-2): every Unicode format character (Cf) — bidi
    // overrides/isolates, zero-widths, soft hyphen, word joiner, invisible
    // operators — plus the C1 controls (U+0080-U+009F, category Cc), U+061C,
    // U+180E and the astral tag block U+E0000-U+E007F, which can carry hidden
    // text to agents reading bodies.
    // MSG-FIX-3 (operator pick: option b): the supplementary variation
    // selectors U+E0100-U+E01EF (category Mn, hidden-text capable) and the
    // blank-rendering fillers U+3164, U+115F, U+1160, U+FFA0, U+2800. The BMP
    // variation selectors U+FE00-U+FE0F stay untouched — emoji need them.
    const NEUTRAL_RE = /[\u0080-\u009F\p{Cf}\u061C\u180E\u{E0000}-\u{E007F}\u{E0100}-\u{E01EF}\u3164\u115F\u1160\uFFA0\u2800]/gu;

    function sanitizeChainText(s) {
        return String(s).replace(NEUTRAL_RE, (ch) => `[U+${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}]`);
    }

    window.sanitizeChainText = sanitizeChainText;
})();
