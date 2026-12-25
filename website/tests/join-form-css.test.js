/**
 * @jest-environment node
 */

const fs = require('fs');
const path = require('path');

const WEBSITE_ROOT = path.join(__dirname, '..');

describe('home join form chrome', () => {
  test('index.html composes hub-form, endpoint inputs, and btn primary', () => {
    const html = fs.readFileSync(path.join(WEBSITE_ROOT, 'index.html'), 'utf8');
    const formOpen = html.match(/<form[^>]*id="join-form"[^>]*>/);
    expect(formOpen).not.toBeNull();
    expect(formOpen[0]).toContain('hub-form');
    expect(html).toContain('id="join-node-id" class="endpoint"');
    expect(html).toContain('class="btn btn-primary" id="join-submit"');
    expect(html).toContain('class="btn btn-secondary" hidden>Try again');
  });
});
