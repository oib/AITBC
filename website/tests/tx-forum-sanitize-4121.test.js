/**
 * @jest-environment jsdom
 *
 * AUDIT-WS-TX-FORUM-BADGE-LINK-AND-PAYLOAD-DUMP-NOT-SANITIZED-1 (#4121):
 * the forum badge link must carry the RAW topic (the placeholder text
 * would query a topic that does not exist) while the badge display and
 * the payload JSON dump go through the shared sanitizeChainText —
 * including the MSG-FIX-3 character set tx.js used to lack.
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

const ZWSP = '\u200B';
const SUPPL_VS = '\u{E0100}';
const BIDI = '\u202E';

const TOPIC = `a${ZWSP}b${SUPPL_VS}`;
const PAYLOAD_BODY = `see ${BIDI}hidden${ZWSP}text`;

const TX = {
  hash: '0xabc123',
  type: 'MESSAGE',
  status: 'confirmed',
  block_height: 42,
  from: '0xfrom',
  to: '0xto',
  amount_ait: '1 AIT',
  fee_ait: '0 AIT',
  nonce: 7,
  created_at: '2026-12-05T00:00:00Z',
  payload: {
    aitbc_msg: { v: 1, kind: 'post', topic: TOPIC, body: PAYLOAD_BODY },
  },
};

function jsonResponse(obj) {
  return Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve(obj),
  });
}

describe('tx.js forum badge + payload sanitizing (#4121)', () => {
  beforeAll(() => {
    window.history.pushState({}, '', '/tx.html?hash=0xabc123');
    document.body.innerHTML = `
      <div id="loading"></div><div id="content"></div><div id="error" hidden></div>
      <span id="tx-type-badge"></span><span id="tx-hash-display"></span>
      <div id="tx-details"></div>
      <div id="payload-card" hidden><pre id="payload-content"></pre></div>
    `;
    window.aitbcFmt = { type: (v) => v, num: (v) => String(v), date: (v) => v };
    global.fetch = jest.fn((url) => {
      if (url.includes('/api/transactions/')) return jsonResponse(TX);
      return Promise.reject(new Error(`unexpected fetch: ${url}`));
    });
    loadWebsiteScript('status.js');
    loadWebsiteScript('copy.js');
    loadWebsiteScript('textsafety.js');
    loadWebsiteScript('tx.js');
  });

  test('forum badge links the raw topic, displays the sanitized one', async () => {
    document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await Promise.resolve();
    await Promise.resolve();

    const badge = document.querySelector('#tx-details a.badge');
    expect(badge).not.toBeNull();
    const href = badge.getAttribute('href');
    // Raw topic, percent-encoded — the real U+200B/U+E0100 bytes.
    expect(href).toBe(`/topic.html?t=${encodeURIComponent(TOPIC)}`);
    expect(href).toContain(encodeURIComponent(ZWSP));
    expect(href).not.toContain(encodeURIComponent('[U+200B]'));
    // Display text shows placeholders, including the MSG-FIX-3 set.
    expect(badge.textContent).toContain('[U+200B]');
    expect(badge.textContent).toContain('[U+E0100]');
    expect(badge.textContent).not.toContain(ZWSP);
    expect(badge.textContent).not.toContain(SUPPL_VS);
  });

  test('payload dump masks bidi and zero-width characters', async () => {
    await Promise.resolve();
    const dump = document.getElementById('payload-content').textContent;
    expect(dump).toContain('[U+202E]');
    expect(dump).toContain('[U+200B]');
    expect(dump).not.toContain(BIDI);
    expect(dump).not.toContain(ZWSP);
  });
});
