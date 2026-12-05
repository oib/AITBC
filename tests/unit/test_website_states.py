"""WEB-STATES-1 — browser-layer tests for the three data-dependent states
strict CSP and the 30 s chart rebuild can break, on the local fixture server
under the production CSP header.

Covers what the layout suite never exercises:

1. Chart hide + forced rebuild: collapse gives chips; hiding a type must
   survive the 30 s ``refreshData`` rebuild (``hiddenTypes`` + ``update()``),
   the NEW chart instance must report the dataset invisible, and the canvas
   pixels must differ from the all-visible render and match the hidden render.
   The rebuild is forced with ``Emulation.setVirtualTimePolicy`` — no wall
   time is spent waiting for the interval.

2. Search click-through: tx and block rows carry ``data-href``; clicking
   must land on ``/tx.html?hash=`` / ``/block.html?height=`` and the landing
   page must render its type cell humanized.

3. Exchange deposit states: ``/v1/bridge/status`` on / disabled / error must
   leave the form enabled, inert, and inert-with-a-failure-note. A broken
   state must never present a bare ``0`` or empty value as healthy.

Every session injects a ``securitypolicyviolation`` recorder and asserts
zero violations plus zero security-source Log entries. Local fixture data
only — never the live site, no real address, no credential.
"""

import asyncio
import copy
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_website_layout_375 as base

WEBSITE = base.WEBSITE
_BROWSER = base._find_browser()
_HAS_WS = base._websockets_available()


# Mirrors base._STUB_JS but takes the fixture map — a ``{"__status": N,
# "body": ...}`` value replies with that status (exchange 500 case).
def _stub_js(fixtures: dict) -> str:
    return f"""
window.__csp = [];
window.__errors = [];
window.addEventListener('error', e =>
  window.__errors.push('error:' + (e.message || '?') + ' @' + (e.filename || '?') + ':' + (e.lineno || 0)));
window.addEventListener('unhandledrejection', e =>
  window.__errors.push('unhandledrejection:' + (e.reason && e.reason.message ? e.reason.message : String(e.reason))));
document.addEventListener('securitypolicyviolation', e =>
  window.__csp.push((e.violatedDirective || '?') + '|' + (e.blockedURI || '?')));
window.fetch = ((u, opts) => {{
  let p = new URL(u, location.origin).pathname;
  p = p.replace(/^\\/explorer-api/, '');
  const F = {json.dumps(fixtures)};
  const keys = Object.keys(F).sort((a, b) => b.length - a.length);
  for (const k of keys) {{
    if (p === k || p.startsWith(k)) {{
      const v = F[k];
      if (v && typeof v === 'object' && '__reject' in v) {{
        return Promise.reject(new Error(v.__reject === true ? 'fixture reject' : String(v.__reject)));
      }}
      if (v && typeof v === 'object' && '__status' in v) {{
        return Promise.resolve(new Response(JSON.stringify(v.body || {{}}),
          {{status: v.__status, headers: {{'Content-Type': 'application/json'}}}}));
      }}
      return Promise.resolve(new Response(JSON.stringify(v),
        {{status: 200, headers: {{'Content-Type': 'application/json'}}}}));
    }}
  }}
  return Promise.resolve(new Response('{{}}', {{status: 200,
    headers: {{'Content-Type': 'application/json'}}}}));
}});
"""


def _fixtures(**overrides):
    f = copy.deepcopy(base._FIXTURES)
    f.update(overrides)
    return f


def _exceptions(events: list[dict]) -> list[str]:
    out = []
    for ev in events:
        if ev.get("method") != "Runtime.exceptionThrown":
            continue
        det = ev.get("params", {}).get("exceptionDetails", {})
        exc = det.get("exception", {})
        out.append(exc.get("description") or det.get("text", "uncaught"))
    return out


def _security_log_entries(events: list[dict]) -> list[str]:
    bad = []
    for ev in events:
        if ev.get("method") != "Log.entryAdded":
            continue
        e = ev["params"]["entry"]
        if e.get("source") == "security" or "Refused" in e.get("text", ""):
            bad.append(e.get("text", ""))
    return bad


async def _cdp_call(
    ws, counters: dict, events: list, method: str, params: dict | None = None, session: str | None = None
) -> dict:
    counter = counters["session" if session is not None else "browser"]
    counter[0] += 1
    payload = {"id": counter[0], "method": method, "params": params or {}}
    if session is not None:
        payload["sessionId"] = session
    await ws.send(json.dumps(payload))
    while True:
        msg = json.loads(await ws.recv())
        if "id" not in msg:
            events.append(msg)
            continue
        if msg["id"] == counter[0]:
            if "error" in msg:
                raise AssertionError(f"CDP {method}: {msg['error']}")
            return msg


async def _wait_truthy(send, expr: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = await send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        if res.get("result", {}).get("result", {}).get("value"):
            return
        await asyncio.sleep(0.3)


async def _eval_step(send, expr: str, results: list, last: dict) -> dict:
    res = await send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
    val = res.get("result", {}).get("result", {}).get("value")
    if val is None:
        return last
    parsed = json.loads(val) if isinstance(val, str) else val
    results.append(parsed if not isinstance(parsed, dict) else dict(parsed))
    return parsed


async def _run_step(kind: str, arg: object, ssend: object, results: list, last: dict) -> dict:
    if kind == "sleep":
        await asyncio.sleep(arg)
    elif kind == "vt":
        await ssend(
            "Emulation.setVirtualTimePolicy",
            {"policy": "pauseIfNetworkFetchesPending", "budget": arg},
        )
        await asyncio.sleep(4)
    elif kind == "wait":
        await _wait_truthy(ssend, arg)
    else:
        last = await _eval_step(ssend, arg, results, last)
    return last


async def _cdp_steps(ws_url: str, url: str, stub_js: str, steps: list, width: int = 375) -> dict:
    """One CDP session running sequential steps on a FRESH tab per call —
    virtual-time overrides and init scripts must not bleed across sessions
    (a leftover setVirtualTimePolicy froze every later page load). Step forms:

    - ``("eval", expr)``      — Runtime.evaluate, last JSON result kept
    - ``("sleep", seconds)``  — real-time pause
    - ``("vt", ms)``          — Emulation.setVirtualTimePolicy budget advance
    - ``("wait", expr)``      — poll every 0.3 s (max 10 s) until truthy;
      for readiness after async rendering instead of racing a fixed sleep
    """
    import websockets

    events: list[dict] = []
    last: dict = {}
    results: list = []
    async with websockets.connect(ws_url, max_size=50 * 1024 * 1024) as ws:
        counters = {"browser": [0], "session": [10000]}

        async def send(method: str, params: dict | None = None, session: str | None = None) -> dict:
            return await _cdp_call(ws, counters, events, method, params, session)

        target = await send("Target.createTarget", {"url": "about:blank"})
        target_id = target["result"]["targetId"]
        attached = await send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session = attached["result"]["sessionId"]

        try:
            await send("Page.enable", session=session)
            await send("Runtime.enable", session=session)
            await send("Log.enable", session=session)
            await send(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                session=session,
            )
            await send("Page.addScriptToEvaluateOnNewDocument", {"source": stub_js}, session=session)
            await send("Page.navigate", {"url": url}, session=session)
            await asyncio.sleep(2.5)

            async def ssend(method: str, params: dict) -> dict:
                return await send(method, params, session=session)

            for kind, arg in steps:
                last = await _run_step(kind, arg, ssend, results, last)
            await base._cdp_drain(ws, events)
        finally:
            try:
                await send("Target.closeTarget", {"targetId": target_id})
            # best-effort target cleanup
            except Exception:  # noqa: BLE001,S110
                pass
    last["_steps"] = results
    last["_events"] = events
    return last


@unittest.skipUnless(_BROWSER and _HAS_WS, "skipped: no browser (chromium on PATH) or no websockets package")
class TestStatesBrowser(unittest.TestCase):
    """Chart rebuild, search click-through, exchange deposit states — under
    the production CSP, zero violations allowed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        handler = partial(base._CspHandler, directory=str(WEBSITE))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.httpd_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.httpd_thread.start()
        cls.addClassCleanup(cls.httpd.shutdown)

        cls.cdp_port = cls._free_port()
        cls.proc = subprocess.Popen(
            [
                _BROWSER,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--remote-debugging-port={cls.cdp_port}",
                "--remote-allow-origins=*",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.addClassCleanup(cls.proc.terminate)
        cls.ws_url = None
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.cdp_port}/json/list", timeout=1) as r:
                    tabs = json.load(r)
                if tabs:
                    cls.ws_url = tabs[0]["webSocketDebuggerUrl"]
                    break
            except Exception:  # noqa: BLE001,S110
                pass
            time.sleep(0.25)
        if not cls.ws_url:
            raise unittest.SkipTest("skipped: browser did not open a CDP endpoint")

    @staticmethod
    def _free_port() -> int:
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}/{path}"

    def _run(self, path: str, stub_js: str, steps: list, width: int = 375) -> dict:
        r = asyncio.run(_cdp_steps(self.ws_url, self._url(path), stub_js, steps, width))
        self.assertEqual([], _security_log_entries(r["_events"]), "CSP/security Log entries")
        return r

    # ── 1. Chart: hidden type survives the 30 s rebuild ─────────────────

    def test_chart_hidden_type_survives_rebuild(self) -> None:
        stub = _stub_js(_fixtures())
        steps = [
            ("wait", "!!window.activityChartInstance"),
            (
                "eval",
                """(() => {
  const c = window.activityChartInstance;
  if (!c) return JSON.stringify({err: 'no chart'});
  c.options.animation = false;      // deterministic paint
  c.update('none');
  window.__chart0 = c;
  window.__pxFull = document.getElementById('activity-chart').toDataURL();
  return JSON.stringify({ok: true, chips: document.querySelectorAll('#legend-chips button').length});
})()""",
            ),
            (
                "eval",
                """(() => {
  const chip = document.querySelector('#legend-chips button');
  if (!chip) return JSON.stringify({err: 'no chips'});
  chip.click();
  const c = window.activityChartInstance;
  c.update('none');
  window.__pxHidden = document.getElementById('activity-chart').toDataURL();
  return JSON.stringify({vis0: c.isDatasetVisible(0),
    pressed: chip.getAttribute('aria-pressed')});
})()""",
            ),
            ("vt", 35000),  # fast-forward past the 30 s refreshData interval
            ("wait", "window.activityChartInstance && window.activityChartInstance !== window.__chart0"),
            (
                "eval",
                """(() => {
  const c = window.activityChartInstance;
  if (!c) return JSON.stringify({err: 'no chart after rebuild'});
  c.options.animation = false;
  c.update('none');
  const px = document.getElementById('activity-chart').toDataURL();
  const chip = document.querySelector('#legend-chips button');
  return JSON.stringify({
    newInstance: c !== window.__chart0,
    vis0: c.isDatasetVisible(0),
    chipPressed: chip ? chip.getAttribute('aria-pressed') : null,
    pxEqHidden: px === window.__pxHidden,
    pxEqFull: px === window.__pxFull,
    csp: window.__csp,
  });
})()""",
            ),
        ]
        r = self._run("explorer.html", stub, steps)
        self.assertNotIn("err", r, r.get("err"))
        self.assertTrue(r["newInstance"], "rebuild must produce a new chart instance")
        self.assertFalse(r["vis0"], "hidden type visible again after rebuild")
        self.assertEqual("false", r["chipPressed"], "re-rendered chip lost its off state")
        self.assertTrue(r["pxEqHidden"], "repaint differs from the hidden render")
        self.assertFalse(r["pxEqFull"], "hidden render equals the all-visible render")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    # ── 2. Search: tx and block rows land on the right pages ────────────

    _SEARCH_TX_FIXTURE = {
        "transactions": [
            {
                "tx_hash": "0x" + "aa" * 32,
                "type": "BRIDGE_LOCK",
                "sender": "0x" + "cd" * 20,
                "recipient": "0x" + "ef" * 20,
                "value": "5",
                "block_height": 48690,
                "timestamp": "2026-10-15T21:00:00Z",
            }
        ]
    }
    _SEARCH_BLOCKS_FIXTURE = {
        "blocks": [
            {
                "height": 48691,
                "hash": "0x" + "ab" * 32,
                "txCount": 1,
                "proposer": "0x" + "ef" * 20,
                "timestamp": "2026-10-15T21:00:00Z",
            }
        ]
    }

    def test_search_click_tx_lands_on_tx_page(self) -> None:
        stub = _stub_js(
            _fixtures(
                **{
                    "/api/transactions/search": self._SEARCH_TX_FIXTURE,
                    "/api/transactions/": {
                        "tx_hash": "0x" + "aa" * 32,
                        "hash": "0x" + "aa" * 32,
                        "type": "BRIDGE_LOCK",
                        "value": "5",
                        "fee": "0.01",
                        "nonce": 7,
                        "created_at": "2026-10-15T21:00:00Z",
                        "status": "confirmed",
                        "sender": "0x" + "cd" * 20,
                        "recipient": "0x" + "ef" * 20,
                        "block_height": 48690,
                    },
                }
            )
        )
        steps = [
            (
                "eval",
                """(() => {
  const row = document.querySelector('#txs-list [data-href]');
  if (!row) return JSON.stringify({err: 'no tx row'});
  const href = row.getAttribute('data-href');
  row.click();
  return JSON.stringify({href});
})()""",
            ),
            ("wait", "location.pathname === '/tx.html'"),
            ("wait", "(document.getElementById('tx-type-badge') || {textContent: ''}).textContent === 'Bridge lock'"),
            (
                "eval",
                """(() => {
  const u = new URL(location.href);
  const badge = document.getElementById('tx-type-badge');
  const typeCell = [...document.querySelectorAll('td')].map(t => t.textContent)
    .find(t => /Bridge lock/.test(t));
  return JSON.stringify({path: u.pathname, hash: u.searchParams.get('hash'),
    badge: badge ? badge.textContent : null,
    typeCell: typeCell || null, csp: window.__csp});
})()""",
            ),
        ]
        r = self._run("search.html?query=bridge", stub, steps)
        self.assertNotIn("err", r, r.get("err"))
        self.assertEqual("/tx.html", r["path"], "tx row did not land on tx.html")
        self.assertEqual("0x" + "aa" * 32, r["hash"], "landing URL lost the tx hash")
        self.assertEqual("Bridge lock", r["badge"], "tx page type badge not humanized")
        self.assertIsNotNone(r["typeCell"], "tx page type cell not humanized")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_search_click_block_lands_on_block_page(self) -> None:
        stub = _stub_js(_fixtures(**{"/api/blocks/by-address/": self._SEARCH_BLOCKS_FIXTURE}))
        steps = [
            (
                "eval",
                """(() => {
  const row = document.querySelector('#blocks-list [data-href]');
  if (!row) return JSON.stringify({err: 'no block row'});
  const href = row.getAttribute('data-href');
  row.click();
  return JSON.stringify({href});
})()""",
            ),
            ("wait", "location.pathname === '/block.html'"),
            (
                "wait",
                "document.getElementById('block-kind-badge') && "
                "document.getElementById('block-kind-badge').textContent.trim() !== ''",
            ),
            (
                "eval",
                """(() => {
  const u = new URL(location.href);
  const badge = document.getElementById('block-kind-badge');
  return JSON.stringify({path: u.pathname, height: u.searchParams.get('height'),
    badge: badge ? badge.textContent : null, csp: window.__csp});
})()""",
            ),
        ]
        r = self._run("search.html?query=bridge", stub, steps)
        self.assertNotIn("err", r, r.get("err"))
        self.assertEqual("/block.html", r["path"], "block row did not land on block.html")
        self.assertEqual("48691", r["height"], "landing URL lost the block height")
        self.assertEqual("Block", r["badge"], "block page badge not humanized")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    # ── 3. Exchange deposit: bridge on / off / error states ──────────────

    _STATUS_READY = {
        "status": "ready",
        "enabled": True,
        "deposit_address": "0x" + "de" * 20,
        "min_deposit": "0.01",
        "fee_rate": 0.02,
        "network": "fixture-net",
    }
    _DEPOSIT_READY = {
        "status": "ready",
        "estimate": {
            "estimated_ait_amount": "1234.5",
            "ait_recipient": "0x" + "aa" * 20,
            "eth_amount": "0.5",
            "eth_usd_price": "-",
            "ait_usd_price": "-",
        },
        "instructions": {
            "send_eth_to": "0x" + "de" * 20,
            "amount_eth": "0.5",
            "transaction_data_hex": "0xdead",
            "min_deposit": "0.01",
        },
    }

    _FORM_STATE_JS = """(() => {
  const ids = ['eth-amount', 'ait-address', 'calculate-deposit-btn'];
  const note = document.getElementById('bridge-offline-note');
  const retry = document.getElementById('bridge-retry-btn');
  const status = document.getElementById('bridge-status-text');
  const shown = el => !!el && !el.hidden && getComputedStyle(el).display !== 'none';
  return JSON.stringify({
    disabled: ids.map(i => document.getElementById(i).disabled),
    noteShown: shown(note), noteText: note ? note.textContent : null,
    retryShown: shown(retry),
    statusText: status ? status.textContent : null,
    depositAddr: (document.getElementById('deposit-address') || {}).textContent,
    csp: window.__csp,
  });
})()"""

    def _bridge_run(self, status_fixture: dict, extra_steps: list | None = None) -> dict:
        stub = _stub_js(
            _fixtures(
                **{
                    "/v1/bridge/status": status_fixture,
                    "/v1/bridge/deposit": self._DEPOSIT_READY,
                }
            )
        )
        steps = [
            ("wait", "(document.getElementById('bridge-status-text') || {textContent: ''}).textContent !== 'Loading...'"),
            ("eval", self._FORM_STATE_JS),
        ] + (extra_steps or [])
        return self._run("exchange.html", stub, steps)

    def test_deposit_form_enabled_when_bridge_ready(self) -> None:
        r = self._bridge_run(self._STATUS_READY)
        self.assertEqual([False, False, False], r["disabled"], "form inert while bridge proven on")
        self.assertFalse(r["noteShown"], "offline note shown while bridge on")
        self.assertFalse(r["retryShown"], "retry shown while bridge on")
        self.assertEqual("0x" + "de" * 20, r["depositAddr"], "deposit address not rendered")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_deposit_calculator_returns_estimate(self) -> None:
        steps = [
            (
                "eval",
                """(() => {
  document.getElementById('eth-amount').value = '0.5';
  document.getElementById('ait-address').value = '0x' + 'aa'.repeat(20);
  document.getElementById('calculate-deposit-btn').click();
  return JSON.stringify({clicked: true});
})()""",
            ),
            (
                "wait",
                "!document.getElementById('deposit-estimate').hidden || !document.getElementById('deposit-error').hidden",
            ),
            (
                "eval",
                """(() => {
  const est = document.getElementById('deposit-estimate');
  const err = document.getElementById('deposit-error');
  const shown = el => !!el && !el.hidden && getComputedStyle(el).display !== 'none';
  return JSON.stringify({
    estShown: shown(est), errShown: shown(err),
    errText: err ? err.textContent : null,
    ait: document.getElementById('estimated-ait').textContent,
    addr: document.getElementById('deposit-address').textContent,
    instr: document.getElementById('deposit-instructions') ? !document.getElementById('deposit-instructions').hidden : null,
    csp: window.__csp,
  });
})()""",
            ),
        ]
        r = self._bridge_run(self._STATUS_READY, steps)
        self.assertTrue(r["estShown"], "estimate panel hidden after a valid deposit calc")
        self.assertFalse(r["errShown"], f"error shown on valid calc: {r['errText']}")
        self.assertEqual("1234.5", r["ait"], "calculated AIT amount wrong or empty")
        self.assertEqual("0x" + "de" * 20, r["addr"], "deposit instruction address wrong or empty")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_deposit_form_inert_when_bridge_disabled(self) -> None:
        r = self._bridge_run({"status": "maintenance", "enabled": False, "message": "deposits disabled for upgrade"})
        self.assertEqual([True, True, True], r["disabled"], "form live while bridge disabled")
        self.assertTrue(r["noteShown"], "offline note hidden while bridge disabled")
        self.assertIn("disabled", r["noteText"] or "", "offline note carries no reason")
        self.assertTrue(r["retryShown"], "no retry offered while bridge disabled")
        self.assertNotIn(r["statusText"], ("", None), "status text empty — bare blank state")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_deposit_form_inert_when_bridge_status_errors(self) -> None:
        r = self._bridge_run({"__status": 500, "body": {}})
        self.assertEqual([True, True, True], r["disabled"], "form live after a 500 status")
        self.assertTrue(r["noteShown"], "offline note hidden after a 500 status")
        self.assertIn("HTTP 500", r["statusText"] or "", "500 not surfaced in the status text")
        self.assertTrue(r["retryShown"], "no retry offered after a 500 status")
        # The trust rule: a failed state must never look like a healthy 0.
        self.assertNotIn((r["statusText"] or "").strip(), ("", "0", "unknown — "), "bare/empty status after 500")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    # ── 4. WEB-FAILSTATES-1: failure must not render as empty or stuck ──

    _VIS_LOADING_JS = """(() => {
  const vis = el => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const sels = SELS;
  return JSON.stringify({
    stillLoading: [...document.querySelectorAll(sels)]
      .filter(vis).map(e => e.textContent.trim().slice(0, 80)),
  });
})()"""

    def _visible_loading(self, container_selector: str) -> str:
        return self._VIS_LOADING_JS.replace(
            "SELS", json.dumps(container_selector + " .loading, " + container_selector + " .loading-text")
        )

    def test_alerts_history_500_not_shown_as_empty(self) -> None:
        stub = _stub_js(_fixtures(**{"/api/alerts/history": {"__status": 500, "body": {"detail": "boom"}}}))
        steps = [
            ("wait", "(document.getElementById('events-container')||{textContent:''}).textContent.length > 0"),
            ("sleep", 0.5),
            (
                "eval",
                """(() => {
  const box = document.getElementById('events-container');
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return JSON.stringify({
    text: box ? box.textContent.trim() : null,
    stillLoading: box ? [...box.querySelectorAll('.loading')].filter(vis).map(e => e.textContent.trim()) : null,
    csp: window.__csp,
  });
})()""",
            ),
        ]
        r = self._run("operator-alerts.html", stub, steps)
        self.assertIsNotNone(r["text"])
        self.assertNotIn("No alert events recorded", r["text"], "history 500 rendered as a healthy empty list")
        self.assertRegex(r["text"], r"unavailable|HTTP 500|failed", "history failure not named")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_alerts_unreachable_replaces_placeholders(self) -> None:
        stub = _stub_js(
            _fixtures(
                **{
                    "/api/alerts/history": {"__reject": True},
                    "/api/alerts": {"__reject": True},
                    "/api/journal/recent": {"__reject": True},
                    "/api/journal/counts": {"__reject": True},
                }
            )
        )
        steps = [
            ("wait", "(document.getElementById('firing-container')||{textContent:''}).textContent.length > 0"),
            ("sleep", 1.0),
            ("eval", self._visible_loading("#firing-container")),
            ("eval", self._visible_loading("#events-container")),
            ("eval", "JSON.stringify({csp: window.__csp})"),
        ]
        r = self._run("operator-alerts.html", stub, steps)
        firing = r["_steps"][-3]["stillLoading"]
        events = r["_steps"][-2]["stillLoading"]
        self.assertEqual([], firing, f"firing placeholders never replaced: {firing}")
        self.assertEqual([], events, f"events placeholders never replaced: {events}")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_alerts_journal_500_names_the_reason(self) -> None:
        stub = _stub_js(_fixtures(**{"/api/journal/recent": {"__status": 503, "body": {}}}))
        steps = [
            ("wait", "(document.getElementById('journal-container')||{textContent:''}).textContent.length > 0"),
            ("sleep", 0.5),
            (
                "eval",
                """(() => {
  const box = document.getElementById('journal-container');
  return JSON.stringify({text: box ? box.textContent.trim() : null, csp: window.__csp});
})()""",
            ),
        ]
        r = self._run("operator-alerts.html", stub, steps)
        self.assertIsNotNone(r["text"])
        self.assertNotIn("deploying", r["text"], "journal 503 presented a made-up deploying reason")
        self.assertRegex(r["text"], r"HTTP 503|unavailable", "journal failure not named")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_alerts_journal_network_throw_keeps_last_good(self) -> None:
        # #297: a fetch *throw* (not an HTTP status) must not clobber the
        # last-good journal — the stale note rides the __journal_error path.
        stub = _stub_js(_fixtures())
        steps = [
            ("wait", "!!document.querySelector('#journal-container .table-wrap')"),
            ("sleep", 0.3),
            (
                "eval",
                """(() => {
  const real = window.fetch;
  window.fetch = (u, o) => String(u).includes('/api/journal/recent')
    ? Promise.reject(new Error('fixture network throw'))
    : real(u, o);
  document.getElementById('journal-unit').dispatchEvent(new Event('change'));
  return JSON.stringify('armed');
})()""",
            ),
            ("sleep", 0.8),
            (
                "eval",
                """JSON.stringify({
  note: (document.querySelector('#journal-container .endpoint-note')||{textContent:null}).textContent,
  rows: document.querySelectorAll('#journal-container .table-wrap tbody tr').length,
  unreachable: (document.getElementById('journal-container')||{textContent:''}).textContent
      .includes('endpoint unreachable'),
  csp: window.__csp,
  errs: window.__errors,
})""",
            ),
        ]
        r = self._run("operator-alerts.html", stub, steps)
        self.assertRegex(r["note"] or "", r"last good journal", "stale note missing after a journal network throw")
        self.assertGreaterEqual(r["rows"], 1, "last-good journal rows were dropped on a throw")
        self.assertFalse(r["unreachable"], "throw fell back to the clobbering unreachable branch")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")
        self.assertEqual([], r["errs"], f"uncaught errors: {r['errs']}")

    def _dashboard_no_placeholder(self, page: str, containers: list[str], overrides: dict) -> dict:
        stub = _stub_js(_fixtures(**overrides))
        steps = [("sleep", 3.0)] + [("eval", self._visible_loading(sel)) for sel in containers]
        steps += [("eval", "JSON.stringify({csp: window.__csp})")]
        r = self._run(page, stub, steps)
        for sel, res in zip(containers, r["_steps"][1:-1], strict=False):
            self.assertEqual(
                [], res["stillLoading"], f"{page} {sel}: placeholder left beside failure note: {res['stillLoading']}"
            )
        return r

    def test_customer_dashboard_500_clears_placeholders(self) -> None:
        r = self._dashboard_no_placeholder(
            "customer-dashboard.html",
            ["#cust-jobs-table", "#cust-wallets-table"],
            {"/v1/market/jobs": {"__status": 500, "body": {}}, "/api/analytics/top-addresses": {"__status": 500, "body": {}}},
        )
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_shop_dashboard_500_clears_placeholders(self) -> None:
        r = self._dashboard_no_placeholder(
            "shop-dashboard.html",
            ["#shop-jobs-table", "#shop-gpus-table", "#shop-offers-table", "#shop-wallets-table"],
            {
                "/v1/market/jobs": {"__status": 500, "body": {}},
                "/v1/market/gpu/list": {"__status": 500, "body": {}},
                "/v1/market/offer": {"__status": 500, "body": {}},
                "/api/analytics/top-addresses": {"__status": 500, "body": {}},
            },
        )
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_explorer_top_addresses_500_clears_placeholder(self) -> None:
        stub = _stub_js(_fixtures(**{"/api/analytics/top-addresses": {"__status": 500, "body": {}}}))
        steps = [
            ("wait", "(document.getElementById('ta-source')||{textContent:''}).textContent.length > 0"),
            ("sleep", 0.5),
            ("eval", self._visible_loading("#top-addresses-container")),
            ("eval", "JSON.stringify({csp: window.__csp})"),
        ]
        r = self._run("explorer.html", stub, steps)
        still = r["_steps"][-2]["stillLoading"]
        self.assertEqual([], still, f"leaderboard placeholder left beside failure note: {still}")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_exchange_book_instant_failure_no_uncaught(self) -> None:
        # Every fetch rejects in the same microtask — exchange-book.js runs
        # before status.js defines aitbcFmt, so the refresh() failure path
        # must not touch it unguarded (WEB-FAILSTATES-1 item 4).
        reject_all = {
            "/v1/": {"__reject": True},
            "/api/": {"__reject": True},
            "/explorer-api": {"__reject": True},
            "/exchange-api": {"__reject": True},
        }
        stub = _stub_js(_fixtures(**reject_all))
        steps = [
            ("sleep", 2.5),
            ("eval", "JSON.stringify({errs: window.__errors || null, csp: window.__csp})"),
        ]
        r = self._run("exchange.html", stub, steps)
        self.assertEqual([], r["errs"] or _exceptions(r["_events"]), "uncaught error on instantly failing fetch")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")

    def test_exchange_book_ladder_symmetry_and_funded_flags(self) -> None:
        # WEB-EXCHANGE-BOOK-1: the bids table must carry the same thead as the
        # asks table (ladderRow appends 5 tds to both), the 'unfunded' badge may
        # appear only on levels that actually hold unfunded orders, and the
        # maker cell must surface the API's node label.
        def order(oid, side, price, funded, node):
            return {
                "id": oid,
                "order_type": side,
                "amount": "1",
                "price": price,
                "total": price,
                "filled": "0",
                "remaining": "1",
                "status": "open",
                "created_at": "2026-12-03 12:00:00",
                "node": node,
                "expiry_height": 46500,
                "funded_state": funded,
                "out_of_band": False,
            }

        book = {
            "buys": [order(5, "BUY", "0.00017", "funded", "node0")],
            "sells": [
                order(14, "SELL", "0.000182", "funded", "hub"),
                order(9, "SELL", "0.00019", "unfunded", "node2"),
            ],
            "levels": {"bids": [], "asks": []},
            "price_band": {"low": "0.00016", "high": "0.00019"},
        }
        stub = _stub_js(_fixtures(**{"/exchange-api/orderbook": book, "/exchange-api/trades": []}))
        steps = [
            ("wait", "!document.getElementById('ob-ladder').hidden"),
            (
                "eval",
                """JSON.stringify({
  askHeads: document.querySelectorAll('#ob-asks-body')[0]
      .closest('table').querySelectorAll('thead th').length,
  bidHeads: document.querySelectorAll('#ob-bids-body')[0]
      .closest('table').querySelectorAll('thead th').length,
  unfundedBadges: [...document.querySelectorAll('#ob-ladder .ob-unfunded')]
      .filter(e => !e.closest('tr').classList.contains('ob-stale')).length,
  bidMaker: document.querySelector('#ob-bids-body tr td:nth-child(4)').textContent,
  askMakers: [...document.querySelectorAll('#ob-asks-body tr td:nth-child(4)')]
      .map(e => e.textContent),
  csp: window.__csp,
})""",
            ),
        ]
        r = self._run("exchange.html", stub, steps)
        row = r["_steps"][-1]
        self.assertEqual(5, row["askHeads"], "asks table thead column count changed")
        self.assertEqual(5, row["bidHeads"], "bids table missing/mismatched thead (WEB-EXCHANGE-BOOK-1)")
        self.assertEqual(1, row["unfundedBadges"], "unfunded badge must appear only on the unfunded level")
        self.assertEqual("node0", row["bidMaker"], "maker cell must show the node label")
        self.assertIn("hub", row["askMakers"], "ask maker cell missing node label")
        self.assertEqual([], row["csp"], f"CSP violations: {row['csp']}")

    def test_marketplace_long_endpoint_wraps_in_list_row(self) -> None:
        # WEB-MARKET-ENDPOINT-1: a 120+ char endpoint must render as an
        # .offer-list-item row (label "Endpoint:") inside .offer-details-list
        # and produce no horizontal overflow at 375 px.
        endpoint = "https://" + "a" * 110 + ".example.com/v1/market/offer/plugin"
        offer = {
            "plugin_id": "whisper-base",
            "node_id": "node-" + "7f3e" * 12,
            "provider_address": "0x" + "ab" * 20,
            "service_type": "inference",
            "model": "whisper-large-v3",
            "price": "1.5",
            "price_unit": "AIT",
            "gpu_name": "RTX 4090",
            "gpu_device": "GPU-0",
            "public_endpoint": endpoint,
            "status": "active",
            "description": "fixture offer",
        }
        stub = _stub_js(_fixtures(**{"/v1/market/offer": {"offers": [offer]}}))
        steps = [
            ("wait", "!!document.querySelector('#offers-container .offer-card')"),
            ("sleep", 0.5),
            (
                "eval",
                """JSON.stringify({
  listLabels: [...document.querySelectorAll('.offer-list-item .offer-list-label')].map(e => e.textContent.trim()),
  detailLabels: [...document.querySelectorAll('.offer-details .offer-detail-label')].map(e => e.textContent.trim()),
  overflow: document.documentElement.scrollWidth > window.innerWidth,
  scrollW: document.documentElement.scrollWidth,
  innerW: window.innerWidth,
  // Page width alone is masked by the card's overflow:hidden — assert the
  // value actually fits inside its own box (validator finding, follow-up 1).
  valueSpill: [...document.querySelectorAll('.offer-list-item .offer-list-value')]
      .map(v => v.scrollWidth - v.clientWidth),
  rowSpill: [...document.querySelectorAll('.offer-list-item')]
      .map(v => v.scrollWidth - v.clientWidth),
  csp: window.__csp,
  errs: window.__errors,
})""",
            ),
        ]
        r = self._run("marketplace.html", stub, steps)
        self.assertIn("Endpoint:", r["listLabels"], "Endpoint must be an offer-list-item row")
        self.assertNotIn("Endpoint", r["detailLabels"], "Endpoint must not be a detail tile")
        self.assertFalse(r["overflow"], f"horizontal overflow at 375 px: scrollW {r['scrollW']} > innerW {r['innerW']}")
        spill = [s for s in r["valueSpill"] + r["rowSpill"] if s > 0]
        self.assertEqual([], spill, f"offer-list content spills its box: {r['valueSpill']} {r['rowSpill']}")
        self.assertEqual([], r["csp"], f"CSP violations: {r['csp']}")
        self.assertEqual([], r["errs"], f"uncaught errors: {r['errs']}")

    def test_marketplace_offer_list_item_stacks_column_at_375(self) -> None:
        # WEB-RIDERS-2 / #298: the @media (max-width:640px) block must stack
        # .offer-list-item to column and give .offer-list-value >= ~70% of
        # the card width at 375 px. Fails if the stacking block is removed.
        offer = {
            "plugin_id": "whisper-base",
            "node_id": "node-" + "7f3e" * 12,
            "provider_address": "0x" + "ab" * 20,
            "service_type": "inference",
            "price": "1.5",
            "price_unit": "AIT",
            "status": "active",
            "public_endpoint": "https://marketplace-fixture.example.com/api/very/long/endpoint/path/for/stacking",
        }
        stub = _stub_js(_fixtures(**{"/v1/market/offer": {"offers": [offer]}}))
        steps = [
            ("wait", "!!document.querySelector('#offers-container .offer-list-item')"),
            ("sleep", 0.5),
            (
                "eval",
                """JSON.stringify({
  directions: [...document.querySelectorAll('.offer-list-item')]
      .map(it => getComputedStyle(it).flexDirection),
  ratios: [...document.querySelectorAll('.offer-list-item')].map(it => {
    const v = it.querySelector('.offer-list-value');
    const card = it.closest('.offer-card') || it;
    return v && card.clientWidth ? +(v.clientWidth / card.clientWidth).toFixed(3) : 0;
  }),
  innerW: window.innerWidth,
  errs: window.__errors,
})""",
            ),
        ]
        r = self._run("marketplace.html", stub, steps)
        self.assertEqual(375, r["innerW"], f"fixture viewport not 375px: {r['innerW']}")
        not_col = [d for d in r["directions"] if d != "column"]
        self.assertEqual([], not_col, f".offer-list-item not stacked at 375px: {r['directions']}")
        # The value column must be *able* to occupy >= ~70% of the card —
        # short values legitimately stay narrow (align-items:flex-start
        # does not stretch), so the long endpoint value is the gauge.
        self.assertGreaterEqual(max(r["ratios"], default=0), 0.7, f"value column under 70% of card width: {r['ratios']}")
        self.assertEqual([], r["errs"], f"uncaught errors: {r['errs']}")


if __name__ == "__main__":
    unittest.main()
