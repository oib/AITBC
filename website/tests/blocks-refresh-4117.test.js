/**
 * @jest-environment jsdom
 *
 * #4117 AUDIT-WS-BLOCKS-AUTOREFRESH-WIPES-LOAD-MORE-ROWS-1: the 30 s
 * auto-refresh used to call loadLatestBlocks(true), replacing the whole
 * list and resetting blocksOffset — every block the reader added with
 * Load more vanished half a minute later. refreshHead() now fetches only
 * the newest page and prepends blocks not already on screen.
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

const PAGE_DOM = `
  <div id="blocks-container"></div>
  <div id="load-more-container" hidden><button id="load-more-btn">More</button></div>
  <button id="export-blockchain-btn">Export</button>
  <input id="skip-empty-blocks" type="checkbox">
  <span id="sr-announcer"></span>`;

let routes;
let fetchCalls;

function jsonResponse(body, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}

function page(offset, heights) {
  return jsonResponse({
    blocks: heights.map(h => ({
      height: h,
      hash: `0xhash${h}`,
      proposer: `0xproposer${h}`,
      txCount: 1,
      timestamp: '2026-12-05 10:00:00',
    })),
  });
}

function fetchImpl(url) {
  fetchCalls.push(String(url));
  const m = String(url).match(/offset=(\d+)/);
  const offset = m ? Number(m[1]) : 0;
  for (const [match, fn] of routes) {
    if (match.test(url)) return Promise.resolve(fn(url, offset));
  }
  return Promise.reject(new Error(`unexpected fetch: ${url}`));
}

function heightsInDom() {
  return [...document.querySelectorAll('#blocks-container .block-item')].map(el => Number(el.dataset.height));
}

function offsetsFetched() {
  return fetchCalls
    .map(u => u.match(/offset=(\d+)/))
    .filter(Boolean)
    .map(m => Number(m[1]));
}

// Heights served per offset, newest-first pages of 10.
const page1Initial = [109, 108, 107, 106, 105, 104, 103, 102, 101, 100];
const page2 = [99, 98, 97, 96, 95, 94, 93, 92, 91, 90];
const page1AfterTwoNew = [111, 110, 109, 108, 107, 106, 105, 104, 103, 102];

describe('blocks.html auto-refresh keeps load-more rows (#4117)', () => {
  beforeAll(async () => {
    jest.useFakeTimers();
    document.body.innerHTML = PAGE_DOM;
    window.AITBC_CONFIG = { explorerApiUrl: '', chainId: 'bc' };
    window.lucide = { createIcons: jest.fn() };
    window.aitbcFmt = { date: () => 'TS', time: () => 'T', num: (v) => String(v), type: (v) => v };
    window.escapeHtml = (s) => String(s);
    window.renderBlockCard = (b) =>
      `<div class="endpoint block-item" data-height="${b.height}">h${b.height}</div>`;
    window.applyTxCompositionStyles = () => {};

    routes = [
      [/\/api\/blocks\/latest/, (u, offset) => {
        if (offset === 0) return page(offset, page1Initial);
        if (offset === 10) return page(offset, page2);
        return page(offset, []);
      }],
    ];
    fetchCalls = [];
    global.fetch = fetchImpl;
    loadWebsiteScript('blocks.js');
    document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await jest.advanceTimersByTimeAsync(0);
  });

  afterAll(() => {
    jest.useRealTimers();
  });

  test('30 s refresh prepends only new blocks and preserves load-more rows', async () => {
    // Initial page rendered.
    expect(heightsInDom()).toEqual(page1Initial);

    // Load more: page 2 appended, offset now 20.
    document.getElementById('load-more-btn').click();
    await jest.advanceTimersByTimeAsync(0);
    expect(heightsInDom()).toHaveLength(20);
    expect(heightsInDom().slice(10)).toEqual(page2);

    // Two new blocks seal; the next head page carries them on top.
    routes = [
      [/\/api\/blocks\/latest/, (u, offset) => {
        if (offset === 0) return page(offset, page1AfterTwoNew);
        if (offset === 20) return page(offset, [80, 79, 78, 77, 76, 75, 74, 73, 72, 71]);
        if (offset === 22) return page(offset, [70, 69, 68, 67, 66, 65, 64, 63, 62, 61]);
        if (offset === 10) return page(offset, page2);
        return page(offset, []);
      }],
    ];

    await jest.advanceTimersByTimeAsync(30000);

    const dom = heightsInDom();
    // All 20 prior rows survive; the two new blocks sit on top, in order.
    expect(dom).toHaveLength(22);
    expect(dom.slice(0, 2)).toEqual([111, 110]);
    expect(dom.slice(2)).toEqual([...page1Initial, ...page2]);

    // Load more continues AFTER the held blocks: offset accounts for the
    // two prepended heights (20 held + 2 new = 22).
    document.getElementById('load-more-btn').click();
    await jest.advanceTimersByTimeAsync(0);
    expect(offsetsFetched()).toContain(22);
    expect(heightsInDom()).toHaveLength(32);
  });

  test('refresh with no new blocks leaves the list untouched', async () => {
    const before = heightsInDom();
    await jest.advanceTimersByTimeAsync(30000);
    expect(heightsInDom()).toEqual(before);
    expect(document.querySelectorAll('#blocks-container .block-item')).toHaveLength(before.length);
  });
});
