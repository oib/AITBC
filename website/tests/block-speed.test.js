/**
 * @jest-environment jsdom
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

describe('block-speed.js rate calculation', () => {
  const NOW = Date.parse('2026-12-05T12:00:00Z');
  const H = 3600000;

  beforeAll(() => {
    loadWebsiteScript('status.js');
    loadWebsiteScript('block-speed.js');
  });

  function blocksEvery(seconds, count) {
    const out = [];
    for (let i = 0; i < count; i++) {
      const t = new Date(NOW - i * seconds * 1000).toISOString();
      out.push({ height: 1000 - i, timestamp: t });
    }
    return out;
  }

  test('computeBlocksPerHour — steady 6s cadence ≈ 600 blocks/hour', () => {
    const blocks = blocksEvery(6, 80);
    const r = window.aitbcBlockSpeed.computeBlocksPerHour(blocks, NOW, H);
    expect(r.state).toBe('live');
    expect(r.ratePerHour).toBeGreaterThan(550);
    expect(r.ratePerHour).toBeLessThan(650);
    expect(r.blocksInWindow).toBeGreaterThan(50);
  });

  test('computeBlocksPerHour — single block in window is idle', () => {
    const blocks = [{ height: 42, timestamp: '2026-12-05T11:59:00Z' }];
    const r = window.aitbcBlockSpeed.computeBlocksPerHour(blocks, NOW, H);
    expect(r.state).toBe('idle');
    expect(r.ratePerHour).toBe(0);
    expect(r.headHeight).toBe(42);
  });

  test('computeBlocksPerHour — empty list is no-data', () => {
    expect(window.aitbcBlockSpeed.computeBlocksPerHour([], NOW).state).toBe('no-data');
  });

  test('formatRate shows idle for paused chain', () => {
    const text = window.aitbcBlockSpeed.formatRate({
      state: 'idle',
      ratePerHour: 0,
      lastBlockAgeMs: 600000,
    });
    expect(text).toBe('idle');
  });

  test('formatRate formats live rate with /hr suffix', () => {
    const text = window.aitbcBlockSpeed.formatRate({
      state: 'live',
      ratePerHour: 120.4,
    });
    expect(text).toContain('/hr');
    expect(text).toContain('120');
  });
});
