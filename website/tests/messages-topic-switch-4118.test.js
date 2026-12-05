/**
 * @jest-environment jsdom
 *
 * #4118 AUDIT-WS-MESSAGES-TOPIC-SWITCH-DURING-LOAD-SHOWS-OLD-TOPIC-1:
 * picking a topic while a message read is in flight used to leave the new
 * topic's heading over the old topic's rows — loadMessages(true) returned
 * early on `busy`, nothing re-issued it, and the stale response's cursor
 * was kept for the new topic. selectTopic now bumps a request generation;
 * a superseded reply is dropped and the queued reset always lands.
 *
 * One narrative test: messages.js registers its DOMContentLoaded listener
 * inside an IIFE, so the script is loaded once and the scenario runs
 * switch-during-flight then switch-while-idle in a single pass.
 */

const { loadWebsiteScript } = require('./helpers/loadWebsiteScript');

const PAGE_DOM = `
  <h2 id="messages-heading"></h2>
  <div id="topics-container"></div>
  <div id="messages-container"></div>
  <button id="load-more" hidden>Load more</button>
  <span id="sr-announcer"></span>`;

const TOPICS = {
  topics: [
    { topic: 'alpha', message_count: 2 },
    { topic: 'beta', message_count: 1 },
  ],
};

function jsonResponse(body) {
  return { ok: true, status: 200, json: async () => body };
}

function deferred() {
  let resolve;
  const p = new Promise((r) => { resolve = r; });
  return { p, resolve };
}

function flush() {
  return new Promise((r) => setTimeout(r, 0));
}

function msgPage(topic, body, nextCursor) {
  return {
    messages: [{ topic, kind: 'post', author: '0xabc', body, tx_hash: '0xhash', timestamp: '2026-12-05 10:00:00' }],
    count: 1,
    next_cursor: nextCursor || null,
  };
}

describe('messages.html topic switch during load (#4118)', () => {
  test('superseded reply dropped, queued reset lands, cursor stays per-topic', async () => {
    const msgCalls = [];
    document.body.innerHTML = PAGE_DOM;
    window.aitbcFmt = { date: () => 'TS', time: () => 'T', num: (v) => String(v) };
    global.fetch = jest.fn((url) => {
      if (url.includes('/api/messages/topics')) {
        return Promise.resolve(jsonResponse(TOPICS));
      }
      if (url.includes('/api/messages?')) {
        const d = deferred();
        msgCalls.push({ url, d });
        return d.p;
      }
      return Promise.reject(new Error(`unexpected fetch: ${url}`));
    });
    loadWebsiteScript('textsafety.js');
    loadWebsiteScript('messages.js');
    document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await flush();
    await flush();

    const clickTopic = (name) => {
      const btn = [...document.querySelectorAll('.topic-item')]
        .find((b) => b.querySelector('.topic-item-name').textContent === name);
      btn.click();
    };
    const container = () => document.getElementById('messages-container');

    // Initial 'all' read is in flight (msgCalls[0], no topic param).
    expect(msgCalls).toHaveLength(1);
    expect(msgCalls[0].url).not.toContain('topic=');

    // Switch to beta mid-flight: heading flips, the reset is queued behind
    // the busy gate — no second fetch until the old flight lands.
    clickTopic('beta');
    await flush();
    expect(document.getElementById('messages-heading').textContent).toBe('Topic: beta');
    expect(msgCalls).toHaveLength(1);

    // The stale 'all' reply arrives: it must NOT render under 'Topic: beta'.
    msgCalls[0].d.resolve(jsonResponse(msgPage('alpha', 'ALPHA-BODY-OLD')));
    await flush();
    await flush();
    expect(container().textContent).not.toContain('ALPHA-BODY-OLD');

    // The queued reset now reads topic=beta.
    expect(msgCalls).toHaveLength(2);
    expect(msgCalls[1].url).toContain('topic=beta');

    msgCalls[1].d.resolve(jsonResponse(msgPage('beta', 'BETA-BODY', 'CUR-BETA')));
    await flush();
    await flush();
    expect(container().textContent).toContain('BETA-BODY');
    expect(container().textContent).not.toContain('ALPHA-BODY-OLD');

    // Pagination continues on the NEW topic's cursor — the stale reply's
    // cursor must not leak into the beta stream.
    document.getElementById('load-more').click();
    await flush();
    expect(msgCalls).toHaveLength(3);
    expect(msgCalls[2].url).toContain('topic=beta');
    expect(msgCalls[2].url).toContain('cursor=CUR-BETA');
    msgCalls[2].d.resolve(jsonResponse(msgPage('beta', 'BETA-PAGE2')));
    await flush();
    await flush();
    expect(container().textContent).toContain('BETA-PAGE2');

    // Switch back to 'all' while idle: direct load, no queue needed.
    clickTopic('all');
    await flush();
    expect(msgCalls).toHaveLength(4);
    expect(msgCalls[3].url).not.toContain('topic=');
    msgCalls[3].d.resolve(jsonResponse(msgPage('alpha', 'ALPHA-BODY-NEW')));
    await flush();
    await flush();
    expect(document.getElementById('messages-heading').textContent).toBe('Latest messages');
    expect(container().textContent).toContain('ALPHA-BODY-NEW');
  });
});
