/**
 * @jest-environment jsdom
 */

// #3132 HUB2-TOPO-1: the topology page composes live public sources into an
// SVG island/validator/agent view with per-island drill-down. Sources
// degrade independently — a dead directory must not blank the page.

const fs = require('fs');
const path = require('path');
const { loadWebsiteScript, WEBSITE_ROOT } = require('./helpers/loadWebsiteScript');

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
  chain_id: 'bc-2',
  island_id: 'bc-2-island',
  role: 'hub',
  is_hub: true,
  node_id: 'hub.aitbc.bubuit.net',
  validators: [
    { address: '0xAAA', stake: '1000' },
    { address: '0xBBB', stake: '1000' },
  ],
};

const STATUS = {
  network: { head: { available: true, height: 40673, timestamp: new Date(Date.now() - 5000).toISOString() } },
  consensus: { available: true, mode: 'MultiValidatorPoA + PBFT', active_validators: 2, total_validators: 2, halted: false, below_quorum: false },
};

const BLOCKS = {
  blocks: [
    { height: 1, proposer: '0xaaa' },
    { height: 2, proposer: '0xbbb' },
    { height: 3, proposer: '0xaaa' },
  ],
};

const REP = { total_agents: 3, active_agents: 2 };

const DIRECTORY = {
  agents: [
    { agent_id: 'a1', island_id: 'bc-2-island', status: 'active', capabilities: ['inference', 'gpu-compute'], services: ['llm'], identity_verified: true, last_heartbeat: new Date().toISOString() },
    { agent_id: 'a2', island_id: 'bc-2-island', status: 'active', capabilities: ['inference'], services: ['tts'], identity_verified: false, last_heartbeat: new Date().toISOString() },
    { agent_id: 'a3', island_id: 'island-2', status: 'active', capabilities: ['storage'], services: ['pinning'], identity_verified: true, last_heartbeat: new Date().toISOString() },
  ],
  count: 3,
};

function jsonResponse(body, ok = true, status = 200) {
  return { ok, status, json: async () => body };
}

function router(overrides = {}) {
  const table = {
    '/rpc/network-info': NET,
    '/explorer-api/api/status/public': STATUS,
    '/explorer-api/api/blocks/latest?limit=100': BLOCKS,
    '/v1/reputation/metrics': REP,
    '/v1/agents/directory?limit=500': DIRECTORY,
    ...overrides,
  };
  return jest.fn((url) => {
    const key = Object.keys(table).find((k) => url.startsWith(k));
    if (key && table[key] !== 'REJECT') return Promise.resolve(jsonResponse(table[key]));
    return Promise.reject(new Error('HTTP 503'));
  });
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

async function boot(fetchImpl) {
  document.body.innerHTML = PAGE_DOM;
  global.fetch = fetchImpl;
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
  await flush();
}

loadWebsiteScript('topology.js');

describe('topology.js composition (#3132)', () => {
  test('renders islands, hub styling, validators and summary', async () => {
    await boot(router());
    const canvas = document.getElementById('topo-canvas');
    const groups = canvas.querySelectorAll('.topo-node');
    // 2 islands + 2 validators
    expect(groups.length).toBe(4);
    expect(canvas.querySelector('.topo-node.island.hub')).toBeTruthy();
    expect(canvas.querySelectorAll('.topo-node.validator').length).toBe(2);
    expect(canvas.querySelector('.topo-edge.island-link, .topo-edge.registry-link')).toBeTruthy();
    const summary = document.getElementById('topo-summary').textContent;
    expect(summary).toContain('bc-2');
    expect(summary).toContain('bc-2-island');
    expect(summary).toContain('#40673');
    expect(summary).toContain('2/2 active');
    expect(summary).toContain('3 registered agents');
  });

  test('remote island shows registry-observed agent count', async () => {
    await boot(router());
    const canvas = document.getElementById('topo-canvas');
    const texts = Array.from(canvas.querySelectorAll('.topo-node-sub')).map((n) => n.textContent);
    expect(texts.some((t) => t.includes('1 agent'))).toBe(true);
    expect(texts.some((t) => t.includes('2 agents'))).toBe(true);
  });

  test('clicking an island reveals its statistics', async () => {
    await boot(router());
    const canvas = document.getElementById('topo-canvas');
    // Click the remote island node (island-2).
    const nodes = Array.from(canvas.querySelectorAll('.topo-node.island'));
    const remote = nodes.find((n) => n.textContent.includes('island-2'));
    expect(remote).toBeTruthy();
    remote.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    await flush();
    const card = document.getElementById('island-detail-card');
    expect(card.hidden).toBe(false);
    const detail = document.getElementById('island-detail').innerHTML;
    expect(detail).toContain('island-2');
    expect(detail).toContain('observed via agent registrations');
    expect(detail).toContain('storage');
    expect(detail).toContain('pinning');
  });

  test('local island detail shows consensus and validator proposals', async () => {
    await boot(router());
    const canvas = document.getElementById('topo-canvas');
    const local = Array.from(canvas.querySelectorAll('.topo-node.island'))
      .find((n) => n.textContent.includes('bc-2-island'));
    local.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    await flush();
    const detail = document.getElementById('island-detail').innerHTML;
    expect(detail).toContain('MultiValidatorPoA + PBFT');
    expect(detail).toContain('hub');
    expect(detail).toContain('blocks'); // per-validator proposal counts
    expect(detail).toContain('inference'); // capability histogram
  });

  test('directory outage degrades gracefully, page still renders', async () => {
    await boot(router({ '/v1/agents/directory?limit=500': 'REJECT' }));
    const canvas = document.getElementById('topo-canvas');
    // Only the local island remains — remote islands come from the registry.
    const islands = canvas.querySelectorAll('.topo-node.island');
    expect(islands.length).toBe(1);
    expect(document.getElementById('topo-loading').hidden).toBe(true);
    expect(document.getElementById('topo-error').hidden).toBe(true);
    const sources = document.getElementById('topo-sources').innerHTML;
    expect(sources).toContain('/v1/agents/directory');
    expect(sources).toContain('unavailable');
    expect(document.getElementById('topo-summary').innerHTML).toContain('directory unavailable');
  });

  test('total outage shows the error state', async () => {
    await boot(jest.fn(() => Promise.reject(new Error('down'))));
    expect(document.getElementById('topo-error').hidden).toBe(false);
    expect(document.getElementById('topo-canvas').innerHTML).toBe('');
  });
});

describe('topology.html static contract (#3132)', () => {
  const read = (f) => fs.readFileSync(path.join(WEBSITE_ROOT, f), 'utf8');

  test('page wires canvas, detail card and sources', () => {
    const html = read('topology.html');
    expect(html).toContain('id="topo-canvas"');
    expect(html).toContain('id="island-detail"');
    expect(html).toContain('id="topo-sources"');
    expect(html).toContain('topology.js');
    expect(html).toContain('topology.css');
    expect(html).toContain('>Topology</a>');
  });
});
