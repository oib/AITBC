/**
 * @jest-environment node
 */

// Guard: hub website buttons compose the shared .btn system — legacy one-off
// chrome classes (.bridge-retry, bare .btn-primary) must not reappear in markup.

const fs = require('fs');
const path = require('path');

const WEBSITE_ROOT = path.join(__dirname, '..');

const LEGACY = [
  [/class="[^"]*\bbridge-retry\b/, 'bridge-retry class (use btn btn-secondary)'],
  [/class='[^']*\bbridge-retry\b/, 'bridge-retry class (use btn btn-secondary)'],
  [/class="btn-primary\b/, 'btn-primary without btn base'],
  [/class="btn-secondary\b/, 'btn-secondary without btn base'],
  [/class="copy-btn\b/, 'copy-btn without btn btn-small btn-secondary'],
  [/class='copy-btn\b/, 'copy-btn without btn btn-small btn-secondary'],
];

function surfaceFiles() {
  const names = fs.readdirSync(WEBSITE_ROOT);
  return names
    .filter(f => f.endsWith('.html') || f.endsWith('.js'))
  // tests may mention legacy ids like bridge-retry-btn
    .filter(f => f !== 'button-system.test.js')
    .map(f => path.join(WEBSITE_ROOT, f));
}

describe('shared button system', () => {
  test.each(surfaceFiles().map(f => [path.basename(f), f]))(
    '%s uses composed btn classes only',
    (name, file) => {
      const src = fs.readFileSync(file, 'utf8');
      for (const [re, label] of LEGACY) {
        const m = src.match(re);
        expect({ file: name, label, match: m && m[0] }).toEqual({
          file: name,
          label,
          match: null,
        });
      }
    },
  );
});
