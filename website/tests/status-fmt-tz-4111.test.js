/**
 * @jest-environment jsdom
 *
 * #4111: API timestamps arrive naive UTC ("2026-12-05 10:13:10.305816", no
 * zone). `new Date()`/`Date.parse()` read those as the viewer's LOCAL time,
 * so every page showed UTC digits shifted by the viewer's offset. The shared
 * parser (aitbcFmt.parse, status.js) treats a zone-less string as UTC.
 *
 * Run under a non-UTC TZ so a regression to local-time parsing cannot hide:
 * the naive string must produce the SAME instant as its Z-suffixed twin in
 * every zone.
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

describe('aitbcFmt.parse — naive API timestamps are UTC (#4111)', () => {
  const SAVED_TZ = process.env.TZ;
  beforeAll(() => {
    // Pin a non-UTC zone for this file only — restored in afterAll so
    // sibling test files in the same jest worker are unaffected.
    process.env.TZ = 'America/New_York';
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ height: 1, timestamp: new Date().toISOString() }),
    });
    document.body.innerHTML = '<div class="status-strip"></div>';
    loadWebsiteScript('status.js');
  });
  afterAll(() => {
    if (SAVED_TZ === undefined) delete process.env.TZ;
    else process.env.TZ = SAVED_TZ;
  });

  const NAIVE = '2026-12-05 10:13:10.305816';
  const ZONED = '2026-12-05T10:13:10.305816Z';

  test('zone-less "YYYY-MM-DD HH:mm:ss.ffffff" parses as UTC', () => {
    const d = window.aitbcFmt.parse(NAIVE);
    expect(d).toBeInstanceOf(Date);
    expect(d.getTime()).toBe(Date.parse(ZONED));
    expect(d.toISOString()).toBe('2026-12-05T10:13:10.305Z');
  });

  test('zone-less "YYYY-MM-DDTHH:mm:ss" parses as UTC', () => {
    expect(window.aitbcFmt.parse('2026-12-05T10:13:10').getTime())
      .toBe(Date.parse('2026-12-05T10:13:10Z'));
  });

  test('explicit zones are honoured, not rewritten', () => {
    expect(window.aitbcFmt.parse('2026-12-05T10:13:10+02:00').getTime())
      .toBe(Date.parse('2026-12-05T10:13:10+02:00'));
    expect(window.aitbcFmt.parse('2026-12-05 10:13:10Z').getTime())
      .toBe(Date.parse('2026-12-05T10:13:10Z'));
  });

  test('date-only stays UTC midnight; numbers and Dates pass through', () => {
    expect(window.aitbcFmt.parse('2026-12-05').getTime())
      .toBe(Date.parse('2026-12-05T00:00:00Z'));
    const ms = Date.parse(ZONED);
    expect(window.aitbcFmt.parse(ms).getTime()).toBe(ms);
    const now = new Date();
    expect(window.aitbcFmt.parse(now)).toBe(now);
  });

  test('unparseable input returns null; date()/time()/zone() render it', () => {
    expect(window.aitbcFmt.parse('not-a-date')).toBeNull();
    expect(window.aitbcFmt.parse('')).toBeNull();
    expect(window.aitbcFmt.date('not-a-date')).toBe('-');
    expect(window.aitbcFmt.time('not-a-date')).toBe('');
    expect(window.aitbcFmt.zone('not-a-date')).toBe('');
  });

  test('date()/time() show the same wall-clock digits for naive and zoned input', () => {
    // Under America/New_York the UTC instant is 05:13 local — the OLD bug
    // would have rendered the naive string as "10:13" (local read of UTC
    // digits). Both inputs must render the SAME converted local time.
    expect(window.aitbcFmt.date(NAIVE)).toBe(window.aitbcFmt.date(ZONED));
    expect(window.aitbcFmt.time(NAIVE)).toBe(window.aitbcFmt.time(ZONED));
    expect(window.aitbcFmt.zone(NAIVE)).toBe(window.aitbcFmt.zone(ZONED));
  });
});
