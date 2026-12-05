/**
 * @jest-environment node
 */

// #4110 AUDIT-WS-CSP-BLOCKS-STRING-BUILT-STYLE-ATTRIBUTES-1: the hub sends
// `style-src 'self'` with no 'unsafe-inline', so the browser drops every
// style="…" attribute a script writes into markup — and jsdom does not
// enforce CSP, so no DOM test can see the loss. This static check fails
// when any website script reintroduces an inline-style attribute write.
// The allowed dynamic-styling pattern is the CSSOM one explorer.js uses:
// data-* attributes plus el.style.<prop> / setProperty after insertion.

const fs = require('fs');
const path = require('path');

const WEBSITE_ROOT = path.join(__dirname, '..');

// Attribute syntax inside markup strings, plus the DOM APIs that produce
// the same blocked attribute. `.style.width =` / `.style.setProperty` are
// deliberately not matched — CSSOM property sets are not inline styles.
const FORBIDDEN = [
  [/style="/, 'style=" attribute'],
  [/style='/, "style=' attribute"],
  [/setAttribute\(\s*['"]style['"]/i, "setAttribute('style', …)"],
  [/\.cssText\s*=/, 'el.style.cssText assignment'],
];

function scriptFiles() {
  return fs.readdirSync(WEBSITE_ROOT)
    .filter(f => f.endsWith('.js'))
    .map(f => path.join(WEBSITE_ROOT, f));
}

describe('website scripts under the hub CSP (#4110)', () => {
  test.each(scriptFiles().map(f => [path.basename(f), f]))(
    '%s writes no inline style attributes',
    (name, file) => {
      const src = fs.readFileSync(file, 'utf8');
      for (const [re, label] of FORBIDDEN) {
        const m = src.match(re);
        expect(m).toBeNull();
      }
    },
  );

  test('the scan actually covers the scripts it claims to guard', () => {
    const files = scriptFiles();
    // topology.js and agents.js carried the six audited attributes; if the
    // glob ever stops matching them the guard would silently pass.
    expect(files.map(f => path.basename(f))).toEqual(
      expect.arrayContaining(['topology.js', 'agents.js', 'explorer.js']),
    );
    expect(files.length).toBeGreaterThan(10);
  });
});
