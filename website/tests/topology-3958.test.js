/**
 * @jest-environment jsdom
 */

// #3958 WEB-TOPOLOGY-ISLAND-VALIDATOR-OVERLAP-1: with 4 validators the idx-0
// island bubble landed exactly on validator 0 — both rings start at -pi/2
// and the pole radii (island ry 170 vs validator 150) are only 20px apart.
// The hub's own validator hid under the 'unassigned' island with three label
// rows overlapping. The island ring is now rotated by half the validator
// angular step so positions sit between validator slots.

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

function netWith(nValidators) {
  return {
    chain_id: 'bc-2',
    island_id: 'bc-2-island',
    role: 'hub',
    is_hub: true,
    node_id: 'hub',
    validators: Array.from({ length: nValidators }, (_, i) => ({ address: '0xV' + i, stake: '1000' })),
  };
}

const STATUS = {
  network: { head: { available: true, height: 40673, timestamp: new Date().toISOString() } },
  consensus: { available: true, mode: 'mvpoa', active_validators: 4, total_validators: 4, halted: false, below_quorum: false },
};

function directoryWith(remoteAgents) {
  return {
    agents: [
      { agent_id: 'a1', island_id: 'bc-2-island', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() },
      ...remoteAgents,
    ],
    count: 1 + remoteAgents.length,
  };
}

function jsonResponse(body) {
  return { ok: true, status: 200, json: async () => body };
}

function router(net, directory) {
  const table = {
    '/rpc/network-info': net,
    '/explorer-api/api/status/public': STATUS,
    '/explorer-api/api/blocks/latest?limit=100': { blocks: [] },
    '/v1/reputation/metrics': { total_agents: 1, active_agents: 1 },
    '/v1/agents/directory?limit=500': directory,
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

async function boot(fetchImpl) {
  document.body.innerHTML = PAGE_DOM;
  global.fetch = fetchImpl;
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
  await flush();
}

function positions(selector) {
  return Array.from(document.querySelectorAll(selector)).map((g) => {
    const c = g.querySelector('.topo-node-circle');
    return { x: parseFloat(c.getAttribute('cx')), y: parseFloat(c.getAttribute('cy')) };
  });
}

function minDistance(a, b) {
  let best = Infinity;
  a.forEach((p) => b.forEach((q) => {
    best = Math.min(best, Math.hypot(p.x - q.x, p.y - q.y));
  }));
  return best;
}

// island r=26 + validator r=9 = 35px of pure circle overlap; labels need
// clearance on top of that. 60px keeps even the text rows apart.
const CLEARANCE = 60;

loadWebsiteScript('topology.js');

describe('topology.js island/validator separation (#3958)', () => {
  test('4 validators + 1 remote island: no island within clearance of any validator', async () => {
    await boot(router(netWith(4), directoryWith([{ agent_id: 'r1', island_id: 'unassigned', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() }])));
    const islands = positions('.topo-node.island:not(.hub)');
    const validators = positions('.topo-node.validator');
    expect(islands.length).toBe(1);
    expect(validators.length).toBe(4);
    expect(minDistance(islands, validators)).toBeGreaterThan(CLEARANCE);
  });

  test('4 validators + 2 remote islands: all clear', async () => {
    await boot(router(netWith(4), directoryWith([
      { agent_id: 'r1', island_id: 'unassigned', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() },
      { agent_id: 'r2', island_id: 'isle-b', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() },
    ])));
    const islands = positions('.topo-node.island:not(.hub)');
    const validators = positions('.topo-node.validator');
    expect(islands.length).toBe(2);
    expect(minDistance(islands, validators)).toBeGreaterThan(CLEARANCE);
  });

  test('4 validators + 4 remote islands: all clear', async () => {
    const remotes = ['w', 'x', 'y', 'z'].map((id) => ({ agent_id: 'r' + id, island_id: 'isle-' + id, status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() }));
    await boot(router(netWith(4), directoryWith(remotes)));
    const islands = positions('.topo-node.island:not(.hub)');
    const validators = positions('.topo-node.validator');
    expect(islands.length).toBe(4);
    expect(minDistance(islands, validators)).toBeGreaterThan(CLEARANCE);
  });

  test('zero validators: ring unrotated, no crash, islands render', async () => {
    await boot(router(netWith(0), directoryWith([{ agent_id: 'r1', island_id: 'isle-b', status: 'active', capabilities: [], services: [], last_heartbeat: new Date().toISOString() }])));
    const islands = positions('.topo-node.island');
    expect(islands.length).toBe(2); // hub + remote
  });
});
