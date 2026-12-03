/**
 * @jest-environment jsdom
 */

// #3963 WEB-TOPOLOGY-ISLAND-LABELS-1: island/hub labels rendered inside the
// r26 circle and spilled over its edges — unreadable especially with the
// white selection ring. Labels now sit above every node class with the sub
// below, and capability names ellipsize instead of overlapping the bar.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');
const fs = require('fs');
const path = require('path');

const PAGE_DOM = `
  <div id="topo-summary"></div>
  <div id="topo-canvas"></div>
  <div id="topo-loading"></div>
  <div id="topo-error" hidden></div>
  <div id="island-detail-card" hidden>
    <span id="island-detail-name"></span>
    <div id="island-detail"></div>
  </div>
  <ul id="topo-sources"></ul>`;

const NET = {
  chain_id: 'bc-2', island_id: 'bc-2-island', role: 'hub', is_hub: true, node_id: 'hub',
  validators: [{ address: '0xV0', stake: '1000' }],
};

const STATUS = {
  network: { head: { available: true, height: 100, timestamp: new Date().toISOString() } },
  consensus: { available: true, mode: 'mvpoa', active_validators: 1, total_validators: 1 },
};

const DIRECTORY = {
  agents: [
    { agent_id: 'a1', island_id: 'bc-2-island', status: 'active', capabilities: ['paid_delegation'], services: ['ollama'], last_heartbeat: new Date().toISOString() },
    { agent_id: 'r1', island_id: 'unassigned', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() },
  ],
  count: 2,
};

function jsonResponse(body) {
  return { ok: true, status: 200, json: async () => body };
}

function boot_fetch() {
  const table = {
    '/rpc/network-info': NET,
    '/explorer-api/api/status/public': STATUS,
    '/explorer-api/api/blocks/latest?limit=100': { blocks: [] },
    '/v1/reputation/metrics': { total_agents: 2, active_agents: 2 },
    '/v1/agents/directory?limit=500': DIRECTORY,
  };
  return jest.fn((url) => {
    const key = Object.keys(table).find((k) => url.startsWith(k));
    if (key) return Promise.resolve(jsonResponse(table[key]));
    return Promise.reject(new Error('HTTP 503'));
  });
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

async function boot() {
  document.body.innerHTML = PAGE_DOM;
  global.fetch = boot_fetch();
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
  await flush();
}

loadWebsiteScript('topology.js');

describe('topology.js island label placement (#3963)', () => {
  test('every node class renders its label above the circle and sub below', async () => {
    await boot();
    const groups = Array.from(document.querySelectorAll('.topo-node'));
    expect(groups.length).toBeGreaterThanOrEqual(3); // hub + unassigned + validator
    groups.forEach((g) => {
      const c = g.querySelector('.topo-node-circle');
      const label = g.querySelector('.topo-node-label');
      const cy = parseFloat(c.getAttribute('cy'));
      const r = parseFloat(c.getAttribute('r'));
      const ly = parseFloat(label.getAttribute('y'));
      expect(ly).toBeLessThan(cy - r); // fully clear of the circle edge
      const sub = g.querySelector('.topo-node-sub');
      if (sub) expect(parseFloat(sub.getAttribute('y'))).toBeGreaterThan(cy + r);
    });
  });

  test('capability names carry a title attribute so ellipsis hides nothing', async () => {
    await boot();
    const hub = document.querySelector('.topo-node.island.hub');
    hub.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    const capSpan = document.querySelector('#island-detail .topo-cap-row > span:first-child');
    expect(capSpan).not.toBeNull();
    expect(capSpan.getAttribute('title')).toBe('paid_delegation');
  });

  test('cap-row first column is ellipsized in the stylesheet', () => {
    const css = fs.readFileSync(path.join(__dirname, '..', 'topology.css'), 'utf8');
    const start = css.indexOf('.topo-cap-row > span:first-child');
    expect(start).toBeGreaterThan(-1);
    const block = css.slice(start, css.indexOf('}', start));
    expect(block).toMatch(/text-overflow:\s*ellipsis/);
    expect(block).toMatch(/overflow:\s*hidden/);
    expect(block).toMatch(/white-space:\s*nowrap/);
  });
});
