/**
 * @jest-environment jsdom
 */

// #4114 AUDIT-WS-EXCHANGE-TRACK-POLLS-AN-UNKNOWN-HASH-FOREVER-1: Track
// Deposit read the PREVIOUS lookup's resultEl.dataset.status after a new
// lookup, so tracking an unknown hash right after a pending one started a
// 10 s poll that never stopped. The dataset is now cleared when a lookup
// starts, the poll starts only on a non-terminal result from THAT lookup,
// and the poll is capped at 30 minutes.

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

loadWebsiteScript('exchange.js');

const TRACK_DOM = `
  <input id="track-input" value="">
  <button id="track-deposit-btn"></button>
  <div id="track-error" hidden></div>
  <button id="track-retry-btn" hidden></button>
  <div id="track-result" hidden></div>`;

const PENDING_HASH = '0x' + 'a'.repeat(64);
const UNKNOWN_HASH = '0x' + 'b'.repeat(64);

function depositRow(status) {
  return {
    status,
    eth_amount: '0.05',
    ait_amount: '100',
    ait_recipient: '0xait',
    eth_from_address: '0x' + 'c'.repeat(40),
    created_at: '2026-01-01',
    processed_at: '-',
  };
}

function mockFetch() {
  const calls = [];
  global.fetch = jest.fn((url, opts) => {
    calls.push(String(url));
    if (String(url) === '/v1/bridge/poll-request') {
      return Promise.resolve({ ok: true, json: async () => ({}) });
    }
    if (String(url) === `/v1/bridge/deposit/${PENDING_HASH}`) {
      return Promise.resolve({ ok: true, json: async () => depositRow('pending') });
    }
    if (String(url) === `/v1/bridge/deposit/${UNKNOWN_HASH}`) {
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
    }
    return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
  });
  return calls;
}

function setInput(hash) {
  document.getElementById('track-input').value = hash;
}

describe('exchange.js track deposit polling (#4114)', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    document.body.innerHTML = TRACK_DOM;
  });

  afterEach(() => {
    jest.useRealTimers();
    jest.restoreAllMocks();
  });

  test('a not-found lookup after a pending one starts no poll', async () => {
    const calls = mockFetch();

    setInput(PENDING_HASH);
    await trackDeposit();
    // Sanity: the pending deposit did start its 10 s poll.
    await jest.advanceTimersByTimeAsync(10000);
    expect(calls.filter(u => u.includes(PENDING_HASH)).length).toBeGreaterThan(1);

    // Now track a hash the bridge has never seen.
    setInput(UNKNOWN_HASH);
    await trackDeposit();
    const before = calls.filter(u => u.includes(UNKNOWN_HASH)).length;
    await jest.advanceTimersByTimeAsync(60000);

    // Post-fix: only the single lookupDeposit call for the unknown hash —
    // no repeating poll. Pre-fix this grew by ~6 more calls.
    expect(calls.filter(u => u.includes(UNKNOWN_HASH)).length).toBe(before);
    expect(document.getElementById('track-result').dataset.status).toBe('');
  });

  test('the poll stops after the 30-minute cap with a note', async () => {
    const calls = mockFetch();

    setInput(PENDING_HASH);
    await trackDeposit();

    // ~31 minutes of 10 s polls.
    await jest.advanceTimersByTimeAsync(31 * 60 * 1000);

    const depositCalls = calls.filter(u => u.includes(`/v1/bridge/deposit/${PENDING_HASH}`));
    // 1 initial lookup + at most ~180 polls — far below "forever".
    expect(depositCalls.length).toBeLessThanOrEqual(182);
    expect(depositCalls.length).toBeGreaterThan(150);

    const errEl = document.getElementById('track-error');
    expect(errEl.hidden).toBe(false);
    expect(errEl.textContent).toMatch(/tracking stopped/i);

    // And it stays stopped.
    const settled = depositCalls.length;
    await jest.advanceTimersByTimeAsync(60000);
    expect(calls.filter(u => u.includes(`/v1/bridge/deposit/${PENDING_HASH}`)).length).toBe(settled);
  }, 60000);
});
