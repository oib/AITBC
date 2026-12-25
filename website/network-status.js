// Public network status — sanitized projection only (#3130 HUB2-ALERTS-1).
// Consumes /explorer-api/api/status/public (severity + category incidents,
// never alertnames/hostnames) plus the already-public service endpoints.
// Every widget has an explicit timeout and error state — nothing may sit
// on "Checking…" forever.

const STATUS_API = '/explorer-api/api/status/public';
const REFRESH_MS = 60000;
const FETCH_TIMEOUT_MS = 8000;
// AITBC block cadence is seconds; ten minutes without a head is stale.
const STALE_HEAD_MS = 10 * 60 * 1000;

function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// #4111: zone-less API timestamps are UTC. status.js owns the shared
// parser (aitbcFmt.parse); this fallback applies the same rule inline
// for callbacks that can land before the last deferred script.
function apiTs(v) {
    const p = window.aitbcFmt && window.aitbcFmt.parse;
    if (p) { const d = p(v); return d ? d.getTime() : NaN; }
    const s = String(v == null ? '' : v).trim();
    if (!s) return NaN;
    if (!/([zZ]|[+-]\d{2}:?\d{2})$/.test(s) && !/^\d{4}-\d{2}-\d{2}$/.test(s)) s = s.replace(' ', 'T') + 'Z';
    return Date.parse(s);
}

function ageText(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
    return `${Math.floor(s / 86400)}d`;
}

function fmtTime(iso) {
    if (!iso) return '';
    if (aitbcFmt && aitbcFmt.time) {
        const t = aitbcFmt.time(iso);
        if (t) return t;
    }
    const ms = apiTs(iso);
    return isNaN(ms) ? '' : new Date(ms).toISOString();
}

// fetch + AbortController timeout. Resolves {ok, status, data} or
// {ok:false, error} — callers render the error, never a spinner.
async function fetchJson(url) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
    try {
        const resp = await fetch(url, { headers: { 'Accept': 'application/json' }, signal: ctrl.signal });
        if (!resp.ok) return { ok: false, status: resp.status, error: `HTTP ${resp.status}` };
        try {
            return { ok: true, data: await resp.json() };
        } catch (e) {
            return { ok: false, error: 'reply was not readable' };
        }
    } catch (e) {
        return { ok: false, error: e && e.name === 'AbortError' ? 'timed out' : 'unreachable' };
    } finally {
        clearTimeout(timer);
    }
}

function updateHealthItem(name, up, latency) {
    const item = document.querySelector(`.health-item[data-service="${name}"]`);
    if (!item) return;
    item.removeAttribute('aria-busy');
    const statusEl = item.querySelector('.health-status');
    const latencyEl = item.querySelector('.health-latency');
    statusEl.className = 'health-status ' + (up ? 'up' : 'down');
    latencyEl.textContent = up ? latency : (latency || 'unreachable');
}

function sevClass(severity) {
    const s = String(severity || '').toLowerCase();
    if (s === 'critical') return 'sev-critical';
    if (s === 'warning') return 'sev-warning';
    if (s === 'info') return 'sev-info';
    return 'sev-unknown';
}

// ─── Summary banner ───
function renderSummary(data, serviceErrors) {
    const box = document.getElementById('status-summary');
    if (!box) return;
    const title = box.querySelector('.alerts-summary-title');
    const detail = box.querySelector('.alerts-summary-detail');
    let state, head, tail;

    if (!data) {
        state = 'is-unknown';
        head = 'Network status unknown';
        tail = 'The public status API did not answer.';
    } else {
        const incidents = data.incidents || [];
        const stateLabel = data.incidents_state;
        const degraded = !!(data.consensus && (data.consensus.halted || data.consensus.below_quorum));
        if (stateLabel === 'live' && incidents.length > 0) {
            state = 'is-firing';
            head = `${incidents.length} incident categor${incidents.length === 1 ? 'y' : 'ies'}`;
        } else if (stateLabel === 'live' && degraded) {
            state = 'is-firing';
            head = 'Validator participation degraded';
        } else if (stateLabel === 'live') {
            state = 'is-clear';
            head = 'No incidents';
        } else if (stateLabel === 'last_known') {
            state = 'is-unknown';
            head = 'Incident status unknown';
        } else {
            state = 'is-unknown';
            head = 'Incident status unknown';
        }
        const parts = [];
        if (stateLabel === 'last_known') parts.push('incident feed is last-known state — monitoring degraded');
        else if (stateLabel === 'unavailable') parts.push('incident feed unavailable');
        if (degraded) parts.push('validator participation degraded');
        const svcDown = Object.keys(serviceErrors || {});
        if (svcDown.length) parts.push(`${svcDown.length} service check${svcDown.length === 1 ? '' : 's'} failed`);
        tail = parts.join('. ');
    }
    box.className = 'alerts-summary ' + state;
    title.textContent = head;
    detail.textContent = tail || '';
}

// ─── Island & consensus ───
function renderChain(data) {
    const head = (data && data.network && data.network.head) || {};
    const consensus = (data && data.consensus) || {};
    const note = document.getElementById('chain-note');

    if (!data || head.available !== true) {
        updateHealthItem('island', false, 'unreachable');
        updateHealthItem('blocks', false, 'no head');
        if (note) note.textContent = 'The network status feed did not report a chain head.';
    } else {
        updateHealthItem('island', true, 'reachable');
        const ts = head.timestamp ? apiTs(head.timestamp) : NaN;
        const ageMs = isNaN(ts) ? null : Date.now() - ts;
        const stale = ageMs === null || ageMs > STALE_HEAD_MS;
        updateHealthItem('blocks', !stale, `height ${head.height != null ? head.height : '?'}${ageMs !== null ? ' · ' + ageText(ageMs) + ' ago' : ''}`);
        if (note) note.textContent = stale ? 'Last block is older than expected — production may be degraded.' : '';
    }

    if (!consensus.available) {
        updateHealthItem('validators', false, 'unknown');
    } else {
        const mode = String(consensus.mode || '');
        const n = consensus.active_validators;
        const total = consensus.total_validators;
        const halted = !!(consensus.halted || consensus.below_quorum || /halted/i.test(mode));
        if (/single proposer/i.test(mode) || n == null) {
            updateHealthItem('validators', !halted, halted ? 'halted' : 'single proposer');
        } else {
            const label = `${n}/${total != null ? total : '?'} validators`;
            updateHealthItem('validators', !halted, halted ? `${label} · degraded` : label);
        }
    }
}

// ─── Public services ───
async function probeServices() {
    const errors = {};
    const jobs = [
        ['marketplace', '/v1/market/status', r => r.ok && r.data && r.data.status === 'operational' ? 'operational' : `HTTP ${r.status || '?'}`],
        ['bridge', '/v1/bridge/status', r => {
            if (!r.ok) return `HTTP ${r.status || '?'}`;
            const d = r.data || {};
            if (d.enabled === true) return 'deposits enabled';
            if (d.enabled === false) return 'deposits disabled';
            return 'state unknown';
        }],
        ['registry', '/v1/reputation/metrics', r => {
            if (!r.ok) return `HTTP ${r.status || '?'}`;
            const d = r.data || {};
            const n = d.total_agents;
            const active = d.recent_activity && d.recent_activity.active_agents;
            return n != null ? `${n} agents${active != null ? ` · ${active} active 24h` : ''}` : 'no data';
        }],
        ['explorer', '/explorer-api/api/chain/head', r => r.ok ? 'reachable' : `HTTP ${r.status || '?'}`],
    ];
    await Promise.all(jobs.map(async ([name, url, judge]) => {
        const r = await fetchJson(url);
        if (!r.ok) { errors[name] = r.error; updateHealthItem(name, false, r.error); return; }
        const verdict = judge(r);
        const up = name === 'bridge' ? (r.data && r.data.enabled === true)
            : name === 'marketplace' ? verdict === 'operational'
            : name === 'registry' ? r.data && r.data.total_agents != null
            : r.ok;
        updateHealthItem(name, up, verdict);
    }));
    return errors;
}

// ─── Incidents ───
function renderIncidents(data) {
    const box = document.getElementById('incidents-container');
    const note = document.getElementById('incidents-note');
    if (!box) return;
    if (!data) {
        box.innerHTML = '<p class="alerts-unknown">Incident status unavailable — the public status API did not answer.</p>';
        if (note) note.textContent = 'Public incident categories only — sanitized summary; full alert details and journals are public at /operator-alerts.html.';
        return;
    }
    const incidents = data.incidents || [];
    const stateLabel = data.incidents_state;
    if (stateLabel === 'last_known' && note) {
        note.textContent = 'Showing last-known incident state — live monitoring is degraded. Full alert details are public at /operator-alerts.html.';
    }
    if (stateLabel === 'unavailable') {
        box.innerHTML = '<p class="alerts-unknown">Incident feed unavailable.</p>';
        return;
    }
    if (incidents.length === 0) {
        box.innerHTML = stateLabel === 'last_known'
            ? '<p class="alerts-unknown">No incidents in the last-known state.</p>'
            : '<p class="alerts-clear">No incidents reported.</p>';
        return;
    }
    box.innerHTML = incidents.map(i => `<div class="alert-card ${sevClass(i.severity)}">
        <div class="alert-card-head">
            <span class="sev-badge">${escapeHtml(i.severity || 'unknown')}</span>
            <span class="alert-name">${escapeHtml(i.category || 'network service')}</span>
            ${i.since ? `<span class="alert-since">since ${escapeHtml(fmtTime(i.since) || i.since)}</span>` : ''}
        </div>
    </div>`).join('') +
        '<p class="incidents-cta"><a class="btn btn-primary" href="/operator-alerts.html">View alert details</a></p>';
}

async function loadStatus() {
    const [statusRes, serviceErrors] = await Promise.all([
        fetchJson(STATUS_API),
        probeServices(),
    ]);
    const data = statusRes.ok ? statusRes.data : null;
    renderSummary(data, serviceErrors);
    renderChain(data);
    renderIncidents(data);
    document.getElementById('updated-note').textContent =
        `Checked ${aitbcFmt.time ? aitbcFmt.time() : new Date().toISOString()} — auto-refresh every ${REFRESH_MS / 1000}s`;
}

let statusRefreshTimer = null;

function armStatusRefresh() {
    if (statusRefreshTimer) {
        clearInterval(statusRefreshTimer);
        statusRefreshTimer = null;
    }
    if (document.hidden) {
        return;
    }
    statusRefreshTimer = setInterval(loadStatus, REFRESH_MS);
}

document.addEventListener('DOMContentLoaded', () => {
    loadStatus();
    armStatusRefresh();
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            if (statusRefreshTimer) {
                clearInterval(statusRefreshTimer);
                statusRefreshTimer = null;
            }
        } else {
            loadStatus();
            armStatusRefresh();
        }
    });
});
