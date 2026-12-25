/**
 * @jest-environment jsdom
 */

// #3130 HUB2-ALERTS-1: the public status page renders only the sanitized
// projection — no alertnames, hostnames, or operator diagnostics — and
// every widget resolves to a value or an explicit error, never a stuck
// "Checking…".

const fs = require('fs');
const path = require('path');
const { loadWebsiteScript, WEBSITE_ROOT } = require('./helpers/loadWebsiteScript');

const DOM = `
  <div id="status-summary" class="alerts-summary is-loading">
    <span class="alerts-summary-title"></span><span class="alerts-summary-detail"></span>
  </div>
  <div class="health-grid">
    <div class="health-item" data-service="island"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="blocks"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="validators"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="marketplace"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="bridge"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="registry"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
    <div class="health-item" data-service="explorer"><div class="health-status loading"></div><div class="health-name"></div><div class="health-latency"></div></div>
  </div>
  <p id="chain-note"></p>
  <div id="incidents-container"></div>
  <p id="incidents-note"></p>
  <p id="updated-note"></p>`;

function tile(name) {
  return document.querySelector(`.health-item[data-service="${name}"]`);
}

function latency(name) {
  return tile(name).querySelector('.health-latency').textContent;
}

const STATUS_PAYLOAD = {
  checked_at: 1700000000,
  network: { name: 'AIT Hub Network', head: { available: true, height: 4321, timestamp: new Date().toISOString() } },
  consensus: { available: true, mode: 'MultiValidatorPoA', active_validators: 4, total_validators: 4, halted: false, below_quorum: false },
  incidents: [{ severity: 'warning', category: 'block production', since: '2026-11-28T10:00:00Z' }],
  incidents_state: 'live',
};

function mockFetch(routes) {
  global.fetch = jest.fn((url) => {
    const hit = routes[url];
    if (!hit) return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
    if (hit instanceof Error) return Promise.reject(hit);
    return Promise.resolve({ ok: true, status: 200, json: async () => hit });
  });
}

const ALL_ROUTES = {
  '/explorer-api/api/status/public': STATUS_PAYLOAD,
  '/v1/market/status': { status: 'operational' },
  '/v1/bridge/status': { status: 'ready', enabled: true },
  '/v1/reputation/metrics': { total_agents: 7, recent_activity: { active_agents: 3 } },
  '/explorer-api/api/chain/head': { height: 4321 },
};

describe('network-status.js public rendering (#3130)', () => {
  beforeAll(() => {
    document.body.innerHTML = DOM;
    loadWebsiteScript('status.js');
    loadWebsiteScript('network-status.js');
  });

  test('renders sanitized status: categories not alertnames', async () => {
    mockFetch(ALL_ROUTES);
    await loadStatus();
    const incidents = document.getElementById('incidents-container').innerHTML;
    expect(incidents).toContain('block production');
    expect(incidents).not.toContain('BlockProposal');
    expect(incidents).not.toContain('alertname');
    expect(incidents).toContain(
      'class="btn btn-primary" href="/operator-alerts.html">View alert details</a>',
    );
    expect(tile('validators').querySelector('.health-status').className).toContain('up');
    expect(latency('validators')).toContain('4/4 validators');
    expect(document.querySelector('.alerts-summary-title').textContent).toContain('incident');
  });

  test('failed fetches resolve to explicit errors, not stuck Checking', async () => {
    mockFetch({
      '/explorer-api/api/status/public': new Error('boom'),
      '/v1/market/status': new Error('boom'),
      '/v1/bridge/status': { status: 'ready', enabled: false, message: 'disabled' },
      '/v1/reputation/metrics': { total_agents: 0 },
      '/explorer-api/api/chain/head': { height: 1 },
    });
    await loadStatus();
    expect(document.querySelector('.alerts-summary-title').textContent).toContain('unknown');
    expect(latency('marketplace')).toBe('unreachable');
    expect(tile('marketplace').querySelector('.health-status').className).toContain('down');
    // Bridge disabled is a reported state, tile down with reason.
    expect(tile('bridge').querySelector('.health-status').className).toContain('down');
    expect(latency('bridge')).toBe('deposits disabled');
    // Registry with zero agents still reports a value.
    expect(tile('registry').querySelector('.health-status').className).toContain('up');
    // No widget may still say Checking.
    document.querySelectorAll('.health-latency').forEach(el => {
      expect(el.textContent).not.toContain('Checking');
    });
  });

  test('halted consensus surfaces as degraded', async () => {
    mockFetch({
      ...ALL_ROUTES,
      '/explorer-api/api/status/public': {
        ...STATUS_PAYLOAD,
        consensus: { available: true, mode: 'MultiValidatorPoA (HALTED: no active validators)', halted: true, active_validators: 0, total_validators: 4 },
        incidents: [],
        incidents_state: 'live',
      },
    });
    await loadStatus();
    expect(tile('validators').querySelector('.health-status').className).toContain('down');
    expect(document.querySelector('.alerts-summary-title').textContent).toContain('degraded');
  });
});

describe('page split pins (#3130)', () => {
  const publicHtml = fs.readFileSync(path.join(WEBSITE_ROOT, 'alerts.html'), 'utf8');
  const operatorHtml = fs.readFileSync(path.join(WEBSITE_ROOT, 'operator-alerts.html'), 'utf8');

  test('public page consumes only the sanitized endpoint', () => {
    expect(publicHtml).toContain('/api/status/public');
    expect(publicHtml).not.toContain('/api/alerts');
    expect(publicHtml).not.toContain('/api/journal');
    expect(publicHtml).not.toContain('prometheus');
    // #4124: the bare word "journal" is allowed in prose now that the
    // diagnostics are public by policy — what must stay off the public
    // page are the internal journal references themselves.
    expect(publicHtml).not.toContain('journal-unit');
    expect(publicHtml).not.toContain('Service Journal');
  });

  test('operator page keeps the internal diagnostics', () => {
    expect(operatorHtml).toContain('/api/alerts');
    expect(operatorHtml).toContain('journal-unit');
    expect(operatorHtml).toContain('Service Journal');
    expect(operatorHtml).toContain('Prometheus');
    expect(operatorHtml).toContain('noindex');
  });
});
