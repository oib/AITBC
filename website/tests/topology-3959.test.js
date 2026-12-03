/**
 * @jest-environment jsdom
 */

// #3959 WEB-TOPOLOGY-VALIDATOR-UX-1: validator nodes were display-only
// blobs — the click handler re-rendered the already-selected local island
// (a visible no-op), the r9 dot was too small to hit, and the address label
// rendered at y+4 inside the dot, spilling over it unreadably. Validators
// now carry a generous transparent hit circle, labels sit above/below the
// dot, and clicking one opens a validator detail view in the detail card.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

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

const VALIDATORS = [
  { address: '0xV0', stake: '1000' },
  { address: '0xV1', stake: '1000' },
  { address: '0xV2', stake: '1000' },
  { address: '0xV3', stake: '1000' },
];

const NET = {
  chain_id: 'bc-2',
  island_id: 'bc-2-island',
  role: 'hub',
  is_hub: true,
  node_id: 'hub',
  validators: VALIDATORS,
};

const STATUS = {
  network: { head: { available: true, height: 40673, timestamp: new Date().toISOString() } },
  consensus: { available: true, mode: 'mvpoa', active_validators: 4, total_validators: 4, halted: false, below_quorum: false },
};

const BLOCKS = {
  blocks: [
    { height: 40673, proposer: '0xV0' },
    { height: 40672, proposer: '0xV1' },
    { height: 40671, proposer: '0xV0' },
  ],
};

const DIRECTORY = {
  agents: [
    { agent_id: 'a1', island_id: 'bc-2-island', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() },
  ],
  count: 1,
};

function jsonResponse(body) {
  return { ok: true, status: 200, json: async () => body };
}

function router() {
  const table = {
    '/rpc/network-info': NET,
    '/explorer-api/api/status/public': STATUS,
    '/explorer-api/api/blocks/latest?limit=100': BLOCKS,
    '/v1/reputation/metrics': { total_agents: 1, active_agents: 1 },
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
  global.fetch = router();
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
  await flush();
}

function validatorGroups() {
  return Array.from(document.querySelectorAll('.topo-node.validator'));
}

function clickNode(g) {
  g.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
}

loadWebsiteScript('topology.js');

describe('topology.js validator node UX (#3959)', () => {
  test('every validator carries a transparent hit circle of at least r20', async () => {
    await boot();
    const groups = validatorGroups();
    expect(groups.length).toBe(4);
    groups.forEach((g) => {
      const hit = g.querySelector('.topo-node-hit');
      expect(hit).not.toBeNull();
      expect(parseFloat(hit.getAttribute('r'))).toBeGreaterThanOrEqual(20);
      expect(hit.getAttribute('fill')).toBe('transparent');
    });
  });

  test('validator label renders above the dot and sub below it', async () => {
    await boot();
    validatorGroups().forEach((g) => {
      const c = g.querySelector('.topo-node-circle');
      const label = g.querySelector('.topo-node-label');
      const sub = g.querySelector('.topo-node-sub');
      const cy = parseFloat(c.getAttribute('cy'));
      expect(parseFloat(label.getAttribute('y'))).toBeLessThan(cy);
      expect(parseFloat(sub.getAttribute('y'))).toBeGreaterThan(cy);
    });
  });

  test('clicking a validator opens the validator detail view with address, stake and proposals', async () => {
    await boot();
    clickNode(validatorGroups()[0]);
    const name = document.getElementById('island-detail-name').textContent;
    const detail = document.getElementById('island-detail').textContent;
    expect(name).toContain('validator');
    expect(detail).toContain('0xV0'); // full address, not the shortened form
    expect(detail).toContain('1000'); // stake
    expect(detail).toContain('2 of last 3 blocks'); // v0 proposed 2 of the 3 fixture blocks
    expect(detail).toContain('block #40673'); // most recent proposal height
  });

  test('a validator with no sealed proposals says so explicitly', async () => {
    await boot();
    clickNode(validatorGroups()[3]); // 0xV3 never proposes in the fixture
    const detail = document.getElementById('island-detail').textContent;
    expect(detail).toContain('none in the last 3 blocks');
  });

  test('clicking an island after a validator restores the island detail view', async () => {
    await boot();
    clickNode(validatorGroups()[0]);
    expect(document.getElementById('island-detail').textContent).toContain('0xV0');
    const islands = document.querySelectorAll('.topo-node.island');
    clickNode(islands[0]);
    // the island detail legitimately lists the validators themselves, so the
    // discriminating signal is the heading: validator view vs island id.
    const name = document.getElementById('island-detail-name').textContent;
    expect(name).not.toContain('validator');
    expect(name).toContain('bc-2-island');
  });
});
