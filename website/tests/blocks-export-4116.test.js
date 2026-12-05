/**
 * @jest-environment jsdom
 *
 * #4116 AUDIT-WS-BLOCKS-EXPORT-EMPTY-VALIDATOR-CANCEL-AND-FALSE-SUCCESS-1:
 * blocks.html Export wrote a CSV whose Validator column was always empty
 * (read `block.validator`; the API field is `proposer`), treated Cancel on
 * the count prompt as 100 blocks, and alerted `Exported N blocks` even
 * when block reads had failed.
 *
 * blocks.js wires its listeners inside a DOMContentLoaded closure, so the
 * script is loaded and dispatched ONCE; tests share the DOM and only swap
 * the global fetch/prompt/alert mocks.
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

const PAGE_DOM = `
  <div id="blocks-container"></div>
  <div id="load-more-container" hidden></div>
  <button id="export-blockchain-btn">Export</button>
  <input id="skip-empty-blocks" type="checkbox">
  <button id="load-more-btn">More</button>
  <span id="sr-announcer"></span>`;

function jsonResponse(body, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

function headFetch() {
  return jsonResponse({ height: 3 });
}

function blockFetch(height) {
  return jsonResponse({
    height,
    hash: `0xhash${height}`,
    proposer: `0xproposer${height}`,
    txCount: height,
    timestamp: '2026-12-05 10:00:00',
  });
}

// fetch router shared by every test; per-test overrides live in `routes`.
let routes;
let fetchCalls;

function fetchImpl(url) {
  fetchCalls.push(url);
  for (const [match, fn] of routes) {
    if (match.test(url)) return Promise.resolve(fn(url));
  }
  return Promise.reject(new Error(`unexpected fetch: ${url}`));
}

describe('blocks.html export (#4116)', () => {
  let blobs;
  let alerts;

  beforeAll(async () => {
    document.body.innerHTML = PAGE_DOM;
    window.AITBC_CONFIG = { explorerApiUrl: '/explorer-api', chainId: 'bc-2' };
    window.lucide = { createIcons: jest.fn() };
    window.aitbcFmt = { date: () => 'TS', time: () => 'T', num: (v) => String(v), type: (v) => v };
    window.renderBlockCard = () => '<div class="endpoint"></div>';
    window.applyTxCompositionStyles = () => {};
    // jsdom's Blob has no .text() — capture parts and shim it.
    window.Blob = class {
      constructor(parts, opts) { this.parts = parts; this.type = opts && opts.type; }
      text() { return Promise.resolve(this.parts.join('')); }
    };
    URL.createObjectURL = jest.fn((b) => 'blob:mock');
    URL.revokeObjectURL = jest.fn();
    HTMLAnchorElement.prototype.click = jest.fn();
    loadWebsiteScript('blocks.js');
    routes = [[/\/api\/blocks\/latest/, () => jsonResponse({ blocks: [] })]];
    fetchCalls = [];
    global.fetch = fetchImpl;
    document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await flush();
    await flush();
  });

  beforeEach(() => {
    blobs = [];
    alerts = [];
    fetchCalls = [];
    window.prompt = jest.fn();
    window.alert = jest.fn((m) => alerts.push(m));
    URL.createObjectURL = jest.fn((b) => { blobs.push(b); return 'blob:mock'; });
    routes = [
      [/\/api\/chain\/head/, () => headFetch()],
      [/\/api\/blocks\/latest/, () => jsonResponse({ blocks: [] })],
    ];
  });

  async function runExport() {
    document.getElementById('export-blockchain-btn').click();
    for (let i = 0; i < 8; i++) await flush();
  }

  test('CSV Validator column carries the API proposer field', async () => {
    routes.splice(1, 0, [/\/api\/blocks\/\d+/, (u) => blockFetch(Number(u.match(/blocks\/(\d+)/)[1]))]);
    window.prompt
      .mockReturnValueOnce('2')    // count
      .mockReturnValueOnce('csv'); // format
    await runExport();

    expect(blobs).toHaveLength(1);
    const csv = await blobs[0].text();
    expect(csv).toContain('Height,Hash,Validator,Transaction Count,Timestamp');
    expect(csv).toContain('0xproposer3');
    expect(csv).not.toContain('undefined');
    expect(alerts).toContain('Exported 2 blocks');
  });

  test('Cancel on the count prompt aborts — no block reads, no export', async () => {
    // Format prompt answers 'csv' so the pre-fix code (null -> 100 blocks)
    // would sail through to the block reads; the fix must stop at count.
    routes.splice(1, 0, [/\/api\/blocks\/\d+/, () => blockFetch(1)]);
    window.prompt
      .mockReturnValueOnce(null)
      .mockReturnValueOnce('csv');
    await runExport();

    const blockReads = fetchCalls.filter((u) => /\/api\/blocks\/\d/.test(u));
    expect(blockReads).toHaveLength(0);
    expect(window.prompt).toHaveBeenCalledTimes(1); // format prompt never reached
    expect(blobs).toHaveLength(0);
    expect(alerts.filter((a) => a.startsWith('Exported'))).toHaveLength(0);
  });

  test('failed block reads are counted in the confirmation', async () => {
    routes.splice(1, 0, [/\/api\/blocks\/\d+/, (u) => {
      const h = Number(u.match(/blocks\/(\d+)/)[1]);
      return h === 2 ? jsonResponse({}, 500) : blockFetch(h);
    }]);
    window.prompt
      .mockReturnValueOnce('3')
      .mockReturnValueOnce('csv');
    await runExport();

    expect(alerts.some((a) => a.includes('1 block read failed') && a.includes('partial'))).toBe(true);
  });
});
