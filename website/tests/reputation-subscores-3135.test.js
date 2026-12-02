/**
 * @jest-environment jsdom
 */

// #3135 REP-SERVE-1: public surfaces switch to the computed provider
// subscores — the marketplace badge (legacy explorer count kept only as a
// fetch-failure fallback) and the agents directory/profile measured-
// reputation blocks.
//
// Ordering note: the agents describes run before marketplace.js is loaded.
// agents tests dispatch DOMContentLoaded to boot the IIFE; if marketplace.js
// were already loaded its listener would also fire (fetchOffers + intervals)
// and pollute the fetch mock. marketplace.js registers its own
// DOMContentLoaded listener but it never fires here — the badge is exercised
// through window.fetchReputation / window.loadReputations directly.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

const DIRECTORY_DOM = `
  <select id="filter-capability">
    <option value="">All capabilities</option>
    <option value="inference">inference</option>
    <option value="gpu-compute">gpu-compute</option>
  </select>
  <input id="filter-service" type="search" />
  <button id="filter-apply" type="button"></button>
  <button id="filter-reset" type="button"></button>
  <p id="directory-meta"></p>
  <div id="agent-list"></div>
  <div id="directory-loading"></div>
  <div id="directory-error" hidden></div>`;

const PROFILE_DOM = `
  <div id="profile-loading"></div>
  <div id="profile-content" hidden></div>
  <div id="profile-error" hidden></div>`;

const BADGE_DOM = `
  <div class="reputation-badge" data-provider="0xprov" id="rep-1">
    <span class="rep-score">--</span>
    <span class="rep-level">Loading...</span>
  </div>`;

const AGENT = {
  agent_id: 'agent-1',
  agent_type: 'worker',
  status: 'active',
  capabilities: ['inference'],
  services: ['llm'],
  island_id: 'island-1',
  identity_address: '0x1234567890abcdef1234567890abcdef12345678',
  identity_verified: true,
  profile: { name: 'Shop Agent', reputation: 0.9 },
};

const AGENT_NO_WALLET = {
  ...AGENT,
  agent_id: 'agent-2',
  identity_address: null,
  identity_verified: false,
  profile: { name: 'No Wallet Agent' },
};

// ProviderSubscoresResponse shape (coordinator-api #3135): four ok
// subscores, verified_hw thin, composite 72.5.
const SUBSCORES = {
  provider_key: '0x1234567890abcdef1234567890abcdef12345678',
  provider_kind: 'wallet_address',
  resolved_miner_ids: ['miner-1'],
  resolved_wallet_addresses: ['0x1234567890abcdef1234567890abcdef12345678'],
  success_rate: { score: 92.4, samples: 34, status: 'ok', detail: null },
  settlement_rate: { score: 88.0, samples: 12, status: 'ok', detail: null },
  exec_time: { score: 74.1, samples: 28, status: 'ok', detail: null },
  uptime: { score: 100.0, samples: 1, status: 'ok', detail: null },
  verified_hw: { score: null, samples: 3, status: 'insufficient_data', detail: null },
  performance_score: 72.5,
  min_samples: 10,
  jobs_evaluated: 40,
  calculated_at: '2026-11-26T00:00:00Z',
};

const SUBSCORES_EMPTY = {
  provider_key: '0xghost',
  provider_kind: 'unknown',
  resolved_miner_ids: [],
  resolved_wallet_addresses: [],
  success_rate: { score: null, samples: 4, status: 'insufficient_data', detail: null },
  settlement_rate: { score: null, samples: 2, status: 'insufficient_data', detail: null },
  exec_time: { score: null, samples: 1, status: 'insufficient_data', detail: null },
  uptime: { score: null, samples: 0, status: 'insufficient_data', detail: null },
  verified_hw: { score: null, samples: 0, status: 'insufficient_data', detail: null },
  performance_score: null,
  min_samples: 10,
  jobs_evaluated: 0,
  calculated_at: '2026-11-26T00:00:00Z',
};

// Legacy explorer provider-reputation payload (activity count, not perf).
const LEGACY_REP = { score: 85, level: 'Elite', transactions: 7, days_active: 30, total_volume: 12.5 };

function jsonResponse(body, ok = true, status = 200) {
  return { ok, status, json: async () => body };
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

async function settle(times = 4) {
  for (let i = 0; i < times; i++) await flush();
}

function repFetchCount() {
  return global.fetch.mock.calls.filter((c) => String(c[0]).includes('/v1/reputation/')).length;
}

// Route fetch by URL substring; unknown URLs reject loudly.
function routeFetch(routes) {
  global.fetch.mockImplementation((url) => {
    const u = String(url);
    for (const [needle, responder] of routes) {
      if (u.includes(needle)) return Promise.resolve().then(responder);
    }
    return Promise.reject(new Error('unexpected fetch: ' + u));
  });
}

function directoryRoute(agents) {
  return ['/v1/agents/directory?', () => jsonResponse({ status: 'success', agents, count: agents.length })];
}

function subscoresRoute(body = SUBSCORES) {
  return ['/v1/reputation/provider/', () => jsonResponse(body)];
}

/* ── IntersectionObserver mock ─────────────────────────────────── */

let ioInstances = [];

function installIO() {
  ioInstances = [];
  global.IntersectionObserver = jest.fn(function (callback, options) {
    const inst = {
      callback,
      options,
      targets: [],
      observe: jest.fn((el) => inst.targets.push(el)),
      unobserve: jest.fn(),
      disconnect: jest.fn(),
    };
    ioInstances.push(inst);
    return inst;
  });
}

function latestIO() {
  return ioInstances[ioInstances.length - 1];
}

function intersect(inst, el, isIntersecting = true) {
  inst.callback([{ isIntersecting, target: el }], inst);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

/* ── agents.js boots (same DOM contract as agents-directory-3131) ── */

async function bootDirectory() {
  window.history.pushState({}, '', '/agents.html');
  document.body.innerHTML = DIRECTORY_DOM;
  window.aitbcFmt = { date: (v) => v };
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await settle();
}

async function bootProfile(id) {
  window.history.pushState({}, '', '/agent.html' + (id ? '?id=' + encodeURIComponent(id) : ''));
  document.body.innerHTML = PROFILE_DOM;
  window.aitbcFmt = { date: (v) => v };
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await settle();
}

// Load agents.js once — a second <script> eval would register a second
// DOMContentLoaded listener and double every fetch. marketplace.js stays
// in its describe's beforeAll (see ordering note above).
loadWebsiteScript('agents.js');

/* ══ agents.js — directory mode ══════════════════════════════════ */

describe('agents.js directory measured reputation (#3135)', () => {
  beforeEach(() => {
    global.fetch = jest.fn();
    delete global.IntersectionObserver;
    ioInstances = [];
    document.body.innerHTML = '';
  });

  test('no subscores fetch before a card intersects; line renders on intersection', async () => {
    installIO();
    routeFetch([directoryRoute([AGENT]), subscoresRoute()]);
    await bootDirectory();

    // Cards rendered with hooks, but nothing fetched yet.
    const card = document.querySelector('[data-rep-key]');
    expect(card).toBeTruthy();
    expect(card.getAttribute('data-rep-key')).toBe(AGENT.identity_address);
    expect(card.querySelector('[data-rep-line]').hidden).toBe(true);
    expect(repFetchCount()).toBe(0);

    const inst = latestIO();
    expect(inst.targets).toContain(card);
    intersect(inst, card);
    await settle();

    expect(repFetchCount()).toBe(1);
    const line = card.querySelector('[data-rep-line]');
    expect(line.hidden).toBe(false);
    expect(line.textContent).toBe('Measured reputation: 72.5');
  });

  test('without IntersectionObserver the lazy fetch no-ops cleanly', async () => {
    routeFetch([directoryRoute([AGENT]), subscoresRoute()]);
    await bootDirectory();
    await settle();

    expect(document.querySelector('[data-rep-key]')).toBeTruthy();
    expect(document.querySelector('[data-rep-line]').hidden).toBe(true);
    expect(repFetchCount()).toBe(0);
  });

  test('null performance_score renders the insufficient-data line', async () => {
    installIO();
    routeFetch([directoryRoute([AGENT]), subscoresRoute(SUBSCORES_EMPTY)]);
    await bootDirectory();
    intersect(latestIO(), document.querySelector('[data-rep-key]'));
    await settle();

    const line = document.querySelector('[data-rep-line]');
    expect(line.hidden).toBe(false);
    expect(line.textContent).toBe('Measured reputation: insufficient data');
  });

  test('subscores failure renders nothing — hidden line, directory intact', async () => {
    installIO();
    routeFetch([
      directoryRoute([AGENT]),
      ['/v1/reputation/provider/', () => { throw new Error('HTTP 429'); }],
    ]);
    await bootDirectory();
    const card = document.querySelector('[data-rep-key]');
    intersect(latestIO(), card);
    await settle();

    expect(repFetchCount()).toBe(1);
    const line = card.querySelector('[data-rep-line]');
    expect(line.hidden).toBe(true);
    expect(line.textContent).toBe('');
    expect(document.getElementById('agent-list').innerHTML).toContain('Shop Agent');
  });

  test('cards without identity_address get no hook and no fetch', async () => {
    installIO();
    routeFetch([directoryRoute([AGENT, AGENT_NO_WALLET]), subscoresRoute()]);
    await bootDirectory();

    const bound = document.querySelectorAll('[data-rep-key]');
    expect(bound.length).toBe(1);
    expect(latestIO().targets.length).toBe(1);
    const noWalletCard = Array.from(document.querySelectorAll('.card'))
      .find((c) => c.innerHTML.includes('No Wallet Agent'));
    expect(noWalletCard.querySelector('[data-rep-line]')).toBeNull();

    intersect(latestIO(), bound[0]);
    await settle();
    expect(repFetchCount()).toBe(1);
    // Only the bound wallet was requested — never the agent_id fallback.
    expect(String(global.fetch.mock.calls.find((c) => String(c[0]).includes('/v1/reputation/'))[0]))
      .toContain('/v1/reputation/provider/' + AGENT.identity_address + '/subscores');
  });

  test('in-flight subscores fetches are capped at 4', async () => {
    installIO();
    const agents = Array.from({ length: 6 }, (_, i) => ({
      ...AGENT,
      agent_id: 'agent-' + i,
      identity_address: '0x' + String(i).padStart(40, '0'),
      profile: { name: 'Agent ' + i },
    }));
    const gates = agents.map(() => deferred());
    let call = 0;
    routeFetch([
      directoryRoute(agents),
      ['/v1/reputation/provider/', () => gates[call++].promise.then(() => jsonResponse(SUBSCORES))],
    ]);
    await bootDirectory();

    const inst = latestIO();
    inst.targets.slice().forEach((card) => intersect(inst, card));
    await settle();
    expect(repFetchCount()).toBe(4); // two queued behind the cap

    gates[0].resolve();
    await settle();
    expect(repFetchCount()).toBe(5); // one slot freed, next queued card starts

    gates.forEach((g) => g.resolve());
    await settle();
    expect(repFetchCount()).toBe(6);
    expect(document.querySelectorAll('[data-rep-line]:not([hidden])').length).toBe(6);
  });
});

/* ══ agents.js — profile mode ════════════════════════════════════ */

describe('agents.js profile measured reputation (#3135)', () => {
  beforeEach(() => {
    global.fetch = jest.fn();
    delete global.IntersectionObserver;
    document.body.innerHTML = '';
  });

  test('identity_address keys the subscores fetch; measured block renders', async () => {
    routeFetch([
      ['/v1/agents/directory/', () => jsonResponse({ status: 'success', agent: AGENT })],
      subscoresRoute(),
    ]);
    await bootProfile('agent-1');
    await settle();

    const urls = global.fetch.mock.calls.map((c) => String(c[0]));
    expect(urls.filter((u) => u.includes('/v1/reputation/provider/'))).toHaveLength(1);
    expect(urls.some((u) => u.includes('/v1/reputation/provider/' + AGENT.identity_address + '/subscores'))).toBe(true);

    const html = document.getElementById('profile-content').innerHTML;
    expect(html).toContain('<h3>Measured reputation</h3>');
    expect(html).toContain('72.5');
    expect(html).toContain('Success rate');
    expect(html).toContain('92.4');
    expect(html).toContain('insufficient data');
    // Self-reported row is relabelled, not removed.
    expect(html).toContain('Reputation (self-reported)');
    expect(html).toContain('0.9');
  });

  test('agent without identity_address falls back to the agent_id key', async () => {
    routeFetch([
      ['/v1/agents/directory/', () => jsonResponse({ status: 'success', agent: AGENT_NO_WALLET })],
      subscoresRoute(),
    ]);
    await bootProfile('agent-2');
    await settle();

    const urls = global.fetch.mock.calls.map((c) => String(c[0]));
    expect(urls.some((u) => u.includes('/v1/reputation/provider/agent-2/subscores'))).toBe(true);
    expect(document.getElementById('profile-content').innerHTML).toContain('Measured reputation');
  });

  test('subscores failure renders the profile with no measured block', async () => {
    routeFetch([
      ['/v1/agents/directory/', () => jsonResponse({ status: 'success', agent: AGENT })],
      ['/v1/reputation/provider/', () => jsonResponse({}, false, 404)],
    ]);
    await bootProfile('agent-1');
    await settle();

    const content = document.getElementById('profile-content');
    expect(content.hidden).toBe(false);
    expect(content.innerHTML).toContain('Shop Agent');
    expect(document.getElementById('measured-reputation').innerHTML).toBe('');
    expect(content.innerHTML).not.toContain('<h3>Measured reputation</h3>');
  });
});

/* ══ marketplace.js — provider badge ═════════════════════════════ */

describe('marketplace.js provider badge (#3135)', () => {
  beforeAll(() => {
    window.AITBC_CONFIG = { chainId: 'test-chain' };
    loadWebsiteScript('marketplace.js');
  });

  beforeEach(() => {
    global.fetch = jest.fn();
    document.body.innerHTML = BADGE_DOM;
  });

  test('subscores response renders performance_score, band class and tooltip', async () => {
    global.fetch.mockResolvedValue(jsonResponse(SUBSCORES));
    await window.fetchReputation('0xprov', 'rep-1');

    const badge = document.getElementById('rep-1');
    expect(badge.querySelector('.rep-score').textContent).toBe('72.5');
    const level = badge.querySelector('.rep-level');
    expect(level.textContent).toBe('Trusted');
    expect(level.className).toBe('rep-level rep-trusted');
    expect(badge.title).toContain('success 92.4 (34)');
    expect(badge.title).not.toContain('verified_hw'); // thin subscores stay out of the tooltip
    expect(badge.title).toContain('measured subscores, not activity');
    expect(badge.title).toContain('1 with insufficient data');

    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(String(global.fetch.mock.calls[0][0]))
      .toBe('/v1/reputation/provider/0xprov/subscores');
  });

  test('null performance_score shows insufficient data — no explorer fallback', async () => {
    global.fetch.mockResolvedValue(jsonResponse(SUBSCORES_EMPTY));
    await window.fetchReputation('0xghost', 'rep-1');

    const badge = document.getElementById('rep-1');
    expect(badge.querySelector('.rep-score').textContent).toBe('—');
    const level = badge.querySelector('.rep-level');
    expect(level.textContent).toBe('Insufficient data');
    expect(level.className).toBe('rep-level'); // no rep-* band class
    expect(badge.title).toContain('5 with insufficient data');

    // The ok-but-null subscores response is authoritative: the legacy
    // explorer endpoint must NOT be consulted.
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(String(global.fetch.mock.calls[0][0])).not.toContain('explorer-api');
  });

  test('subscores non-2xx falls back to the legacy explorer path', async () => {
    routeFetch([
      ['/v1/reputation/provider/', () => jsonResponse({}, false, 404)],
      ['/explorer-api/api/analytics/provider-reputation/', () => jsonResponse(LEGACY_REP)],
    ]);
    await window.fetchReputation('0xprov', 'rep-1');

    const badge = document.getElementById('rep-1');
    expect(badge.querySelector('.rep-score').textContent).toBe('85');
    const level = badge.querySelector('.rep-level');
    expect(level.textContent).toBe('Elite');
    expect(level.className).toBe('rep-level rep-elite');
    expect(badge.title).toBe('7 transactions, 30 days active, 12.5 AIT volume');

    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(String(global.fetch.mock.calls[1][0]))
      .toContain('/explorer-api/api/analytics/provider-reputation/0xprov');
  });

  test('subscores network failure also falls back to legacy', async () => {
    routeFetch([
      ['/v1/reputation/provider/', () => Promise.reject(new Error('network down'))],
      ['/explorer-api/api/analytics/provider-reputation/', () => jsonResponse(LEGACY_REP)],
    ]);
    await window.fetchReputation('0xprov', 'rep-1');

    const badge = document.getElementById('rep-1');
    expect(badge.querySelector('.rep-score').textContent).toBe('85');
    expect(badge.querySelector('.rep-level').textContent).toBe('Elite');
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  test('loadReputations wires every data-provider badge', async () => {
    global.fetch.mockResolvedValue(jsonResponse(SUBSCORES));
    document.body.innerHTML = `
      <div class="reputation-badge" data-provider="0xaaa" id="rep-a">
        <span class="rep-score">--</span><span class="rep-level">Loading...</span>
      </div>
      <div class="reputation-badge" data-provider="0xbbb" id="rep-b">
        <span class="rep-score">--</span><span class="rep-level">Loading...</span>
      </div>`;
    window.loadReputations();
    await settle();

    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(String(global.fetch.mock.calls[0][0])).toContain('/v1/reputation/provider/0xaaa/subscores');
    expect(String(global.fetch.mock.calls[1][0])).toContain('/v1/reputation/provider/0xbbb/subscores');
    expect(document.querySelector('#rep-a .rep-score').textContent).toBe('72.5');
    expect(document.querySelector('#rep-b .rep-score').textContent).toBe('72.5');
  });
});
