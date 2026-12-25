/**
 * @jest-environment jsdom
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

describe('search.js landing (no query)', () => {
    beforeAll(() => {
        window.history.replaceState({}, '', '/search.html');
        document.body.innerHTML = `
    <h1 id="page-title">Search</h1>
    <div id="search-landing" class="card" hidden>
      <form id="search-form"><input id="search-input" type="search" /></form>
    </div>
    <div id="loading" class="loading">Searching...</div>
    <div id="content" hidden><span id="query-display"></span>
      <div id="blocks-section" hidden><div id="blocks-list"></div></div>
      <div id="txs-section" hidden><div id="txs-list"></div></div>
      <div id="messages-section" hidden><div id="messages-list"></div></div>
    </div>
    <div id="error" class="loading detail-error" hidden></div>
  `;
        global.aitbcFmt = { type: (t) => t, date: () => '', num: (n) => String(n) };
        global.aitbcCopyBtn = () => '';
        global.sanitizeChainText = (s) => s;
        loadWebsiteScript('search.js');
        document.dispatchEvent(new window.Event('DOMContentLoaded'));
    });

    test('shows search landing instead of missing-query error', async () => {
        await Promise.resolve();
        expect(document.getElementById('search-landing').hidden).toBe(false);
        expect(document.getElementById('error').hidden).toBe(true);
        expect(document.getElementById('error').textContent).toBe('');
        expect(document.getElementById('loading').hidden).toBe(true);
    });
});
