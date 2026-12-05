/**
 * @jest-environment jsdom
 */

// #3131 HUB2-REGISTRY-1: the public agent directory renders the whitelisted
// coordinator projection (identity/capabilities/services/status) with
// capability filters and per-agent profiles — never endpoints or proofs.

const fs = require('fs');
const path = require('path');
const { loadWebsiteScript, WEBSITE_ROOT } = require('./helpers/loadWebsiteScript');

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

const AGENT = {
  agent_id: 'agent-1',
  agent_type: 'worker',
  status: 'active',
  capabilities: ['inference', 'gpu-compute'],
  services: ['llm'],
  island_id: 'island-1',
  chain_id: 'ait-mainnet',
  identity_address: '0x1234567890abcdef1234567890abcdef12345678',
  identity_verified: true,
  version: '1.2',
  last_heartbeat: new Date(Date.now() - 30 * 1000).toISOString(),
  registered_at: new Date(Date.now() - 3600 * 1000).toISOString(),
  profile: { name: 'Shop Agent', reputation: 0.9, models: ['qwen2.5'], description: 'GPU shop node' },
  // Sentinel internals — a pass-through render would leak these.
  endpoints: { http: 'http://192.0.2.9:9999/internal' },
  registered_proof: 'PROOF_SENTINEL',
  load_metrics: { cpu: 99 },
};

function jsonResponse(body, ok = true, status = 200) {
  return { ok, status, json: async () => body };
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

async function bootDirectory() {
  document.body.innerHTML = DIRECTORY_DOM;
  window.aitbcFmt = { date: (v) => v };
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
}

async function bootProfile(id) {
  window.history.pushState({}, '', '/agent.html' + (id ? '?id=' + encodeURIComponent(id) : ''));
  document.body.innerHTML = PROFILE_DOM;
  window.aitbcFmt = { date: (v) => v };
  document.dispatchEvent(new window.Event('DOMContentLoaded'));
  await flush();
  await flush();
}

// Load once — a second <script> eval would redeclare the file's top-level state.
loadWebsiteScript('agents.js');

describe('agents.js directory (#3131)', () => {
  beforeEach(() => {
    global.fetch = jest.fn();
  });

  test('renders whitelisted fields only — no endpoints or proofs', async () => {
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agents: [AGENT], count: 1 }));
    await bootDirectory();
    const html = document.getElementById('agent-list').innerHTML;
    expect(html).toContain('Shop Agent');
    expect(html).toContain('agent-1');
    expect(html).toContain('inference');
    expect(html).toContain('gpu-compute');
    expect(html).toContain('island-1');
    expect(html).toContain('verified identity');
    expect(html).toContain('agent.html?id=agent-1');
    expect(html).not.toContain('192.0.2.9');
    expect(html).not.toContain('PROOF_SENTINEL');
    expect(html).not.toContain('load_metrics');
  });

  test('escapes agent-supplied profile text', async () => {
    const evil = { ...AGENT, profile: { name: '<img src=x onerror=alert(1)>' } };
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agents: [evil], count: 1 }));
    await bootDirectory();
    const html = document.getElementById('agent-list').innerHTML;
    expect(html).not.toContain('<img src=x');
    expect(html).toContain('&lt;img');
  });

  test('capability and service filters become query params', async () => {
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agents: [], count: 0 }));
    await bootDirectory();
    document.getElementById('filter-capability').value = 'gpu-compute';
    document.getElementById('filter-service').value = 'llm';
    document.getElementById('filter-apply').click();
    await flush();
    await flush();
    const url = global.fetch.mock.calls[global.fetch.mock.calls.length - 1][0];
    expect(url).toContain('/v1/agents/directory?');
    expect(url).toContain('capability=gpu-compute');
    expect(url).toContain('service=llm');
  });

  test('reset clears filters and reloads unfiltered', async () => {
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agents: [AGENT], count: 1 }));
    await bootDirectory();
    document.getElementById('filter-capability').value = 'inference';
    document.getElementById('filter-reset').click();
    await flush();
    await flush();
    expect(document.getElementById('filter-capability').value).toBe('');
    const url = global.fetch.mock.calls[global.fetch.mock.calls.length - 1][0];
    expect(url).not.toContain('capability=');
  });

  test('shows error state on fetch failure', async () => {
    global.fetch.mockRejectedValue(new Error('boom'));
    await bootDirectory();
    const err = document.getElementById('directory-error');
    expect(err.hidden).toBe(false);
    expect(err.textContent).toContain('boom');
    expect(document.getElementById('directory-loading').hidden).toBe(true);
  });

  test('empty registry renders an honest empty state', async () => {
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agents: [], count: 0 }));
    await bootDirectory();
    expect(document.getElementById('agent-list').innerHTML).toContain('No agents');
  });
});

describe('agents.js profile (#3131)', () => {
  beforeEach(() => {
    global.fetch = jest.fn();
  });

  test('renders the public profile fields', async () => {
    global.fetch.mockResolvedValue(jsonResponse({ status: 'success', agent: AGENT }));
    await bootProfile('agent-1');
    const html = document.getElementById('profile-content').innerHTML;
    expect(document.getElementById('profile-content').hidden).toBe(false);
    expect(html).toContain('Shop Agent');
    expect(html).toContain('ait-mainnet');
    expect(html).toContain('0x1234567890abcdef1234567890abcdef12345678');
    expect(html).toContain('qwen2.5');
    expect(html).not.toContain('192.0.2.9');
    expect(html).not.toContain('PROOF_SENTINEL');
  });

  test('404 shows a not-found message', async () => {
    global.fetch.mockResolvedValue(jsonResponse({}, false, 404));
    await bootProfile('ghost');
    const err = document.getElementById('profile-error');
    expect(err.hidden).toBe(false);
    expect(err.textContent).toContain('ghost');
  });

  test('missing id shows guidance with a real link, no fetch', async () => {
    await bootProfile(null);
    expect(global.fetch).not.toHaveBeenCalled();
    const err = document.getElementById('profile-error');
    expect(err.hidden).toBe(false);
    // #4122: the directory link must be an element, not literal markup.
    expect(err.textContent).not.toContain('<a');
    const link = err.querySelector('a[href="/agents.html"]');
    expect(link).not.toBeNull();
    expect(link.textContent).toBe('Agent Directory');
    expect(err.textContent).toContain('Missing agent id');
  });
});

describe('agents pages static contract (#3131)', () => {
  const read = (f) => fs.readFileSync(path.join(WEBSITE_ROOT, f), 'utf8');

  test('agents.html wires filters and list containers', () => {
    const html = read('agents.html');
    expect(html).toContain('id="filter-capability"');
    expect(html).toContain('id="filter-service"');
    expect(html).toContain('id="agent-list"');
    expect(html).toContain('agents.js');
    expect(html).toContain('>Agents</a>');
  });

  test('agent.html wires the profile container', () => {
    const html = read('agent.html');
    expect(html).toContain('id="profile-content"');
    expect(html).toContain('agents.js');
    expect(html).toContain('name="robots" content="noindex"');
  });
});
