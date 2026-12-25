/**
 * @jest-environment jsdom
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

describe('search.js ?q= alias', () => {
    beforeAll(() => {
        window.history.replaceState({}, '', '/search.html?q=0xabc');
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
        global.fetch = jest.fn(() =>
            Promise.resolve({
                ok: true,
                status: 200,
                json: async () => ({ transactions: [], blocks: [], messages: [] }),
            }),
        );
        global.aitbcFmt = { type: (t) => t, date: () => '', num: (n) => String(n) };
        global.aitbcCopyBtn = () => '';
        global.sanitizeChainText = (s) => s;
        loadWebsiteScript('search.js');
        document.dispatchEvent(new window.Event('DOMContentLoaded'));
    });

    test('reads q as the search query and runs the API legs', async () => {
        await new Promise((r) => setTimeout(r, 20));
        expect(document.getElementById('query-display').textContent).toBe('0xabc');
        expect(global.fetch).toHaveBeenCalled();
    });
});
