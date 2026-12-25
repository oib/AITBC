// Blockchain speed meter — blocks per hour from recent explorer blocks.
// Fetches /explorer-api/api/blocks/latest (same-origin as blocks.html).
// Pure math lives on window.aitbcBlockSpeed for Jest.

(function () {
    'use strict';

    var WINDOW_MS = 60 * 60 * 1000;
    var FETCH_LIMIT = 120;
    var REFRESH_MS = 60000;
    var MIN_SPAN_MS = 30 * 1000;
    var IDLE_AGE_MS = 3 * 60 * 1000;

    function apiTs(v) {
        var p = window.aitbcFmt && window.aitbcFmt.parse;
        if (p) {
            var d = p(v);
            return d ? d.getTime() : NaN;
        }
        if (v == null) return NaN;
        if (typeof v === 'number') {
            var n = v < 1e12 ? v * 1000 : v;
            return n;
        }
        var s = String(v).trim();
        if (!s) return NaN;
        if (!/([zZ]|[+-]\d{2}:?\d{2})$/.test(s) && !/^\d{4}-\d{2}-\d{2}$/.test(s)) {
            s = s.replace(' ', 'T') + 'Z';
        }
        return Date.parse(s);
    }

    function ageLabel(ms) {
        var s = Math.max(0, Math.round(ms / 1000));
        if (s < 5) return 'just now';
        if (s < 90) return s + ' s ago';
        if (s < 3600) return Math.round(s / 60) + ' min ago';
        if (s < 86400) return Math.round(s / 3600) + ' h ago';
        return Math.round(s / 86400) + ' d ago';
    }

    /**
     * @param {Array<{height?: number, timestamp?: *}>} blocks
     * @param {number} nowMs
     * @param {number} [windowMs]
     * @returns {{
     *   state: 'no-data'|'idle'|'live',
     *   ratePerHour?: number,
     *   blocksInWindow?: number,
     *   spanMs?: number,
     *   headHeight?: number,
     *   lastBlockAgeMs?: number,
     * }}
     */
    function computeBlocksPerHour(blocks, nowMs, windowMs) {
        var win = windowMs == null ? WINDOW_MS : windowMs;
        var now = nowMs == null ? Date.now() : nowMs;
        if (!Array.isArray(blocks) || blocks.length === 0) {
            return { state: 'no-data' };
        }
        var parsed = [];
        for (var i = 0; i < blocks.length; i++) {
            var b = blocks[i];
            var t = apiTs(b && b.timestamp);
            if (!isFinite(t)) continue;
            parsed.push({ height: b.height, t: t });
        }
        if (parsed.length === 0) {
            return { state: 'no-data' };
        }
        parsed.sort(function (a, b) { return b.t - a.t; });
        var newest = parsed[0];
        var cutoff = newest.t - win;
        var inWindow = parsed.filter(function (x) { return x.t >= cutoff; });
        var lastBlockAgeMs = Math.max(0, now - newest.t);

        if (inWindow.length < 2) {
            return {
                state: 'idle',
                ratePerHour: 0,
                blocksInWindow: inWindow.length,
                headHeight: newest.height,
                lastBlockAgeMs: lastBlockAgeMs,
            };
        }

        var oldest = inWindow[inWindow.length - 1];
        var spanMs = Math.max(newest.t - oldest.t, MIN_SPAN_MS);
        var hours = spanMs / 3600000;
        var ratePerHour = inWindow.length / hours;

        var stale = lastBlockAgeMs > IDLE_AGE_MS;
        return {
            state: stale ? 'idle' : 'live',
            ratePerHour: ratePerHour,
            blocksInWindow: inWindow.length,
            spanMs: spanMs,
            headHeight: newest.height,
            lastBlockAgeMs: lastBlockAgeMs,
        };
    }

    function formatRate(result) {
        if (!result || result.state === 'no-data') return '—';
        if (result.state === 'idle' && (!result.ratePerHour || result.ratePerHour < 0.05)) {
            return 'idle';
        }
        var fmt = window.aitbcFmt && window.aitbcFmt.num;
        var n = result.ratePerHour;
        if (!isFinite(n)) return '—';
        var text = fmt ? fmt(n, n >= 100 ? 0 : 1) : String(Math.round(n * 10) / 10);
        return text + ' /hr';
    }

    async function readLatestBlocks(explorerApiUrl, chainId) {
        var base = explorerApiUrl || '/explorer-api';
        var chain = chainId || (window.AITBC_CONFIG && window.AITBC_CONFIG.chainId) || 'bc-2';
        var url = base + '/api/blocks/latest?chain_id=' + encodeURIComponent(chain)
            + '&limit=' + FETCH_LIMIT;
        try {
            var resp = await fetch(url);
            if (!resp.ok) return { ok: false, status: resp.status };
            var data = await resp.json();
            if (!data || !Array.isArray(data.blocks)) {
                return { ok: false, err: 'reply was not the expected shape' };
            }
            return { ok: true, blocks: data.blocks };
        } catch (e) {
            return { ok: false, err: 'network request failed' };
        }
    }

    function setMeterState(root, state, detail) {
        root.className = 'speed-meter facts-strip is-' + (state === 'live' ? 'live' : (state === 'loading' ? 'loading' : 'unknown'));
        var title = root.querySelector('.facts-strip-title');
        var titles = {
            loading: 'Chain speed',
            live: 'Chain speed',
            unknown: 'Chain speed unknown',
        };
        if (title) title.textContent = titles[state] || titles.unknown;
        var detailEl = root.querySelector('.speed-meter-detail');
        if (detailEl) detailEl.textContent = detail || '';
        var retry = root.querySelector('.speed-meter-retry');
        if (retry) retry.hidden = state !== 'unknown';
    }

    function renderMeter(root, result) {
        var rateEl = root.querySelector('.speed-meter-rate');
        var headEl = root.querySelector('.speed-meter-head');
        var ageEl = root.querySelector('.speed-meter-age');
        if (rateEl) {
            rateEl.textContent = formatRate(result);
            if (result && result.state === 'live' && isFinite(result.ratePerHour) && result.ratePerHour > 0.05) {
                var impliedSec = Math.round(3600 / result.ratePerHour);
                rateEl.title = 'Implied mean block interval ~' + impliedSec + ' s (from last hour of blocks)';
            } else {
                rateEl.removeAttribute('title');
            }
        }
        if (headEl) {
            headEl.textContent = result && result.headHeight != null ? String(result.headHeight) : '—';
        }
        if (ageEl) {
            ageEl.textContent = result && isFinite(result.lastBlockAgeMs)
                ? ageLabel(result.lastBlockAgeMs)
                : '—';
        }
        if (result && result.state === 'live') {
            var winMin = Math.round(WINDOW_MS / 60000);
            var sample = result.blocksInWindow != null ? result.blocksInWindow + ' blocks' : 'recent blocks';
            setMeterState(root, 'live', sample + ' in last ' + winMin + ' min');
        } else if (result && result.state === 'idle') {
            setMeterState(root, 'live', 'Low or paused production');
        } else {
            setMeterState(root, 'unknown', 'No timestamped blocks in reply');
        }
    }

    function mountSpeedMeter(root) {
        if (!root || root.__speedMeterBound) return;
        root.__speedMeterBound = true;

        async function refresh() {
            setMeterState(root, 'loading', 'Reading recent blocks…');
            var r = await readLatestBlocks(
                root.getAttribute('data-explorer-api'),
                root.getAttribute('data-chain-id'),
            );
            if (!r.ok) {
                var reason = r.err || ('HTTP ' + (r.status || '?'));
                setMeterState(root, 'unknown', reason + ' — checks again every 60 s');
                var rateEl = root.querySelector('.speed-meter-rate');
                if (rateEl) rateEl.textContent = '—';
                return;
            }
            var computed = computeBlocksPerHour(r.blocks, Date.now(), WINDOW_MS);
            renderMeter(root, computed);
        }

        var retry = root.querySelector('.speed-meter-retry');
        if (retry) retry.addEventListener('click', refresh);
        refresh();
        setInterval(refresh, REFRESH_MS);
    }

    window.aitbcBlockSpeed = {
        WINDOW_MS: WINDOW_MS,
        computeBlocksPerHour: computeBlocksPerHour,
        formatRate: formatRate,
        apiTs: apiTs,
        ageLabel: ageLabel,
    };

    document.addEventListener('DOMContentLoaded', function () {
        var nodes = document.querySelectorAll('.speed-meter[data-block-speed]');
        for (var i = 0; i < nodes.length; i++) {
            mountSpeedMeter(nodes[i]);
        }
    });
})();
