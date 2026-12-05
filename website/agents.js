/* Agent Directory (#3131 HUB2-REGISTRY-1)
 *
 * Two modes on one script:
 *  - agents.html  → directory list with capability/service filters
 *  - agent.html   → single-agent profile (?id=)
 *
 * Data: GET /v1/agents/directory[/<id>] on the agent coordinator — a
 * whitelisted public projection (no endpoints, proofs or load metrics).
 */
(function () {
    'use strict';

    var FETCH_TIMEOUT_MS = 8000;
    var DIRECTORY_LIMIT = 200;

    function escapeHtml(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function el(id) { return document.getElementById(id); }

    function getParam(name) {
        return new URL(window.location.href).searchParams.get(name);
    }

    function fetchJson(url) {
        var ctrl = new AbortController();
        var timer = setTimeout(function () { ctrl.abort(); }, FETCH_TIMEOUT_MS);
        return fetch(url, { signal: ctrl.signal, headers: { 'Accept': 'application/json' } })
            .then(function (resp) {
                if (!resp.ok) {
                    var err = new Error('HTTP ' + resp.status);
                    err.status = resp.status;
                    throw err;
                }
                return resp.json();
            })
            .finally(function () { clearTimeout(timer); });
    }

    // #4111: zone-less API timestamps are UTC. status.js owns the shared
    // parser (aitbcFmt.parse); this fallback applies the same rule inline
    // for callbacks that can land before the last deferred script.
    function apiTs(v) {
        var p = window.aitbcFmt && window.aitbcFmt.parse;
        if (p) { var d = p(v); return d ? d.getTime() : NaN; }
        var s = String(v == null ? '' : v).trim();
        if (!s) return NaN;
        if (!/([zZ]|[+-]\d{2}:?\d{2})$/.test(s) && !/^\d{4}-\d{2}-\d{2}$/.test(s)) s = s.replace(' ', 'T') + 'Z';
        return Date.parse(s);
    }

    function fmtAge(iso) {
        if (!iso) return 'unknown';
        var then = apiTs(iso);
        if (!isFinite(then)) return 'unknown';
        var secs = Math.max(0, Math.round((Date.now() - then) / 1000));
        if (secs < 60) return secs + 's ago';
        if (secs < 3600) return Math.round(secs / 60) + 'm ago';
        if (secs < 86400) return Math.round(secs / 3600) + 'h ago';
        return Math.round(secs / 86400) + 'd ago';
    }

    function shortAddr(addr) {
        if (!addr) return '';
        return addr.length > 14 ? addr.slice(0, 8) + '…' + addr.slice(-4) : addr;
    }

    function chipList(items) {
        if (!items || !items.length) return '<span class="endpoint-note">none</span>';
        return items.map(function (i) {
            return '<span class="badge">' + escapeHtml(i) + '</span>';
        }).join(' ');
    }

    function statusBadge(status) {
        var cls = status === 'active' ? 'badge-primary' : 'badge';
        return '<span class="badge ' + cls + '">' + escapeHtml(status || 'unknown') + '</span>';
    }

    function profileName(agent) {
        var p = agent.profile || {};
        return p.name || agent.agent_id;
    }

    function verifiedBadge(agent) {
        return agent.identity_verified
            ? '<span class="badge badge-primary" title="Identity bound to a wallet key at registration">verified identity</span>'
            : '';
    }

    /* ── Directory mode ─────────────────────────────────────────── */

    function directoryQuery() {
        var params = new URLSearchParams();
        var cap = el('filter-capability');
        var svc = el('filter-service');
        if (cap && cap.value) params.set('capability', cap.value);
        if (svc && svc.value.trim()) params.set('service', svc.value.trim());
        params.set('limit', String(DIRECTORY_LIMIT));
        return params.toString();
    }

    function renderAgentCard(agent) {
        var p = agent.profile || {};
        var rows = '';
        if (p.description) rows += '<p>' + escapeHtml(p.description) + '</p>';
        if (p.models || p.supported_models || p.model) {
            var models = p.models || p.supported_models || [p.model];
            rows += '<p class="endpoint-note">Models: ' + escapeHtml(models.join(', ')) + '</p>';
        }
        if (p.hardware || p.gpu_model) {
            rows += '<p class="endpoint-note">Hardware: ' + escapeHtml([p.hardware, p.gpu_model].filter(Boolean).join(' · ')) + '</p>';
        }
        // #3135: lazy measured-reputation line — only agents with a bound
        // wallet get a fetch (agent_id fallback would double request count).
        var repKey = agent.identity_address || '';
        var repAttrs = repKey ? ' data-rep-key="' + escapeHtml(repKey) + '"' : '';
        var repLine = repKey ? '<p class="endpoint-note measured-rep-line" data-rep-line hidden></p>' : '';
        return '<div class="card card--compact-b"' + repAttrs + '>' +
            '<h3><a href="/agent.html?id=' + encodeURIComponent(agent.agent_id) + '">' + escapeHtml(profileName(agent)) + '</a> ' + statusBadge(agent.status) + ' ' + verifiedBadge(agent) + '</h3>' +
            '<p class="endpoint-note">' + escapeHtml(agent.agent_type || '') +
            (agent.island_id ? ' · island ' + escapeHtml(agent.island_id) : '') +
            (agent.identity_address ? ' · <code title="' + escapeHtml(agent.identity_address) + '">' + escapeHtml(shortAddr(agent.identity_address)) + '</code>' : '') +
            ' · heartbeat ' + escapeHtml(fmtAge(agent.last_heartbeat)) + '</p>' +
            '<p><strong>Capabilities:</strong> ' + chipList(agent.capabilities) + '</p>' +
            '<p><strong>Services:</strong> ' + chipList(agent.services) + '</p>' +
            rows +
            repLine +
            '</div>';
    }

    function loadDirectory() {
        var list = el('agent-list');
        var loading = el('directory-loading');
        var errorBox = el('directory-error');
        var meta = el('directory-meta');
        if (!list) return;
        loading.hidden = false;
        errorBox.hidden = true;
        errorBox.textContent = '';
        meta.textContent = '';
        fetchJson('/v1/agents/directory?' + directoryQuery())
            .then(function (data) {
                loading.hidden = true;
                var agents = (data && data.agents) || [];
                meta.textContent = agents.length + ' agent' + (agents.length === 1 ? '' : 's') +
                    (agents.length >= DIRECTORY_LIMIT ? ' (showing first ' + DIRECTORY_LIMIT + ')' : '');
                if (!agents.length) {
                    list.innerHTML = '<p class="endpoint-note">No agents currently registered' +
                        (directoryQuery() ? ' matching these filters' : '') + '.</p>';
                } else {
                    list.innerHTML = agents.map(renderAgentCard).join('');
                }
                observeMeasuredReputation(list);
            })
            .catch(function (err) {
                loading.hidden = true;
                errorBox.textContent = err && err.name === 'AbortError'
                    ? 'Request timed out — the coordinator did not respond.'
                    : 'Could not load the agent directory (' + (err && err.message ? err.message : 'network error') + ').';
                errorBox.hidden = false;
            });
    }

    function initDirectory() {
        var apply = el('filter-apply');
        var reset = el('filter-reset');
        var svc = el('filter-service');
        if (apply) apply.addEventListener('click', loadDirectory);
        if (reset) reset.addEventListener('click', function () {
            var cap = el('filter-capability');
            if (cap) cap.value = '';
            if (svc) svc.value = '';
            loadDirectory();
        });
        if (svc) svc.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { e.preventDefault(); loadDirectory(); }
        });
        loadDirectory();
    }

    /* ── Measured reputation (#3135 REP-SERVE-1) ─────────────────
     *
     * Per-card lazy fetch of /v1/reputation/provider/<wallet>/subscores.
     * Cards fetch only when scrolled near the viewport, at most
     * REP_FETCH_CONCURRENCY requests in flight, and any failure renders
     * nothing — the directory must never break or retry-storm on it.
     * Where IntersectionObserver is missing (old browsers, jsdom) the
     * whole feature no-ops.
     */

    var REP_FETCH_CONCURRENCY = 4;
    var repInFlight = 0;
    var repQueue = [];
    var repObserver = null;

    function subscoresUrl(key) {
        return '/v1/reputation/provider/' + encodeURIComponent(key) + '/subscores';
    }

    function observeMeasuredReputation(root) {
        // Every directory (re)load drops pending lazy fetches — the cards
        // they targeted are gone. Safe to call with no observer support.
        if (repObserver) { repObserver.disconnect(); repObserver = null; }
        repQueue = [];
        if (typeof IntersectionObserver !== 'function') return;
        var cards = root.querySelectorAll('[data-rep-key]');
        if (!cards.length) return;
        var io = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    io.unobserve(entry.target);
                    repQueue.push(entry.target);
                    pumpMeasuredRep();
                }
            });
        }, { rootMargin: '200px' });
        repObserver = io;
        Array.prototype.forEach.call(cards, function (card) { io.observe(card); });
    }

    function pumpMeasuredRep() {
        while (repInFlight < REP_FETCH_CONCURRENCY && repQueue.length) {
            var card = repQueue.shift();
            repInFlight += 1;
            loadCardReputation(card, function () {
                repInFlight -= 1;
                pumpMeasuredRep();
            });
        }
    }

    function loadCardReputation(card, done) {
        var line = card.querySelector('[data-rep-line]');
        var key = card.getAttribute('data-rep-key');
        if (!line || !key) { done(); return; }
        fetchJson(subscoresUrl(key)).then(
            function (data) {
                var score = data && data.performance_score;
                line.textContent = 'Measured reputation: ' +
                    (score != null && isFinite(Number(score)) ? Number(score).toFixed(1) : 'insufficient data');
                line.hidden = false;
            },
            function () { /* silent — no error UI, no retry storm */ }
        ).then(done, done);
    }

    /* ── Profile mode ───────────────────────────────────────────── */

    function profileRow(label, valueHtml) {
        if (valueHtml === '' || valueHtml == null) return '';
        return '<tr><th scope="row">' + escapeHtml(label) + '</th><td>' + valueHtml + '</td></tr>';
    }

    function renderProfile(agent) {
        var p = agent.profile || {};
        var rows = '';
        rows += profileRow('Agent ID', '<code>' + escapeHtml(agent.agent_id) + '</code>');
        rows += profileRow('Name', escapeHtml(p.name || agent.agent_id));
        rows += profileRow('Type', escapeHtml(agent.agent_type));
        rows += profileRow('Status', statusBadge(agent.status));
        rows += profileRow('Chain', escapeHtml(agent.chain_id || '—'));
        rows += profileRow('Island', escapeHtml(agent.island_id || '—'));
        rows += profileRow('Identity', agent.identity_address
            ? '<code>' + escapeHtml(agent.identity_address) + '</code>' + (agent.identity_verified ? ' ' + verifiedBadge(agent) : '')
            : 'unbound');
        rows += profileRow('Version', escapeHtml(agent.version || '—'));
        if (p.reputation != null) rows += profileRow('Reputation (self-reported)', escapeHtml(String(p.reputation)));
        rows += profileRow('Capabilities', chipList(agent.capabilities));
        rows += profileRow('Services', chipList(agent.services));
        if (p.models || p.supported_models || p.model) {
            var models = p.models || p.supported_models || [p.model];
            rows += profileRow('Models', escapeHtml(models.join(', ')));
        }
        if (p.hardware || p.gpu_model) {
            rows += profileRow('Hardware', escapeHtml([p.hardware, p.gpu_model].filter(Boolean).join(' · ')));
        }
        if (p.description) rows += profileRow('Description', escapeHtml(p.description));
        rows += profileRow('Registered', agent.registered_at ? escapeHtml(aitbcFmt.date(agent.registered_at)) : '—');
        rows += profileRow('Last heartbeat', agent.last_heartbeat ? escapeHtml(aitbcFmt.date(agent.last_heartbeat)) + ' (' + escapeHtml(fmtAge(agent.last_heartbeat)) + ')' : '—');

        return '<div class="card">' +
            '<h2>' + escapeHtml(profileName(agent)) + '</h2>' +
            '<div class="endpoint table-card" role="region" tabindex="0" aria-label="Agent details">' +
            '<table class="block-list-table"><tbody>' + rows + '</tbody></table>' +
            '</div></div>' +
            '<div id="measured-reputation"></div>' +
            '<p class="endpoint-note">Public fields only — endpoints, registration proofs and internal metrics are never published by the directory.</p>';
    }

    function loadProfile() {
        var id = getParam('id');
        var content = el('profile-content');
        var loading = el('profile-loading');
        var errorBox = el('profile-error');
        if (!content) return;
        if (!id) {
            loading.hidden = true;
            // #4122: build the sentence with a real link — assigning the
            // markup snippet via textContent rendered it literally.
            errorBox.textContent = '';
            errorBox.appendChild(document.createTextNode('Missing agent id — open a profile from the '));
            var dirLink = document.createElement('a');
            dirLink.href = '/agents.html';
            dirLink.textContent = 'Agent Directory';
            errorBox.appendChild(dirLink);
            errorBox.appendChild(document.createTextNode('.'));
            errorBox.hidden = false;
            return;
        }
        loading.hidden = false;
        errorBox.hidden = true;
        errorBox.textContent = '';
        fetchJson('/v1/agents/directory/' + encodeURIComponent(id))
            .then(function (data) {
                loading.hidden = true;
                content.innerHTML = renderProfile(data.agent);
                content.hidden = false;
                loadMeasuredReputation(data.agent);
                document.title = profileName(data.agent) + ' — Agent Profile — AITBC';
            })
            .catch(function (err) {
                loading.hidden = true;
                if (err && err.status === 404) {
                    errorBox.textContent = 'No agent registered with id "' + id + '".';
                } else {
                    errorBox.textContent = err && err.name === 'AbortError'
                        ? 'Request timed out — the coordinator did not respond.'
                        : 'Could not load this agent (' + (err && err.message ? err.message : 'network error') + ').';
                }
                errorBox.hidden = false;
            });
    }

    /* Measured reputation block (#3135): the coordinator's computed
     * subscores, kept visually separate from the self-reported profile
     * fields above. Silent on any fetch failure — the profile renders
     * fine without it. */

    var MEASURED_SUBSCORE_LABELS = [
        ['success_rate', 'Success rate'],
        ['settlement_rate', 'Settlement rate'],
        ['exec_time', 'Execution time'],
        ['uptime', 'Uptime'],
        ['verified_hw', 'Verified hardware']
    ];

    function measuredSubscoreOk(sub) {
        return !!sub && sub.status === 'ok' && sub.score != null && isFinite(Number(sub.score));
    }

    function measuredSubscoreSamples(sub) {
        return sub && isFinite(Number(sub.samples)) ? Number(sub.samples) : 0;
    }

    function measuredReputationCard(data) {
        var score = data && data.performance_score;
        var hasScore = score != null && isFinite(Number(score));
        var rows = '';
        MEASURED_SUBSCORE_LABELS.forEach(function (def) {
            var sub = data ? data[def[0]] : null;
            var samples = measuredSubscoreSamples(sub);
            var value = measuredSubscoreOk(sub)
                ? escapeHtml(Number(sub.score).toFixed(1)) + ' <span class="endpoint-note">(' + escapeHtml(String(samples)) + ' samples)</span>'
                : '<span class="endpoint-note">insufficient data (' + escapeHtml(String(samples)) + ' samples)</span>';
            rows += '<tr><th scope="row">' + escapeHtml(def[1]) + '</th><td>' + value + '</td></tr>';
        });
        return '<div class="card card--spaced-t">' +
            '<h3>Measured reputation</h3>' +
            '<p><strong>Performance score:</strong> ' +
            (hasScore
                ? escapeHtml(Number(score).toFixed(1)) + ' <span class="endpoint-note">/ 100 — weighted mean of the measurable subscores</span>'
                : '<span class="endpoint-note">insufficient data — no measurable subscores yet</span>') +
            '</p>' +
            '<div class="endpoint table-card" role="region" tabindex="0" aria-label="Measured reputation subscores">' +
            '<table class="block-list-table"><tbody>' + rows + '</tbody></table>' +
            '</div>' +
            '<p class="endpoint-note">Computed from recorded jobs, payments and miner signals — not self-reported.</p>' +
            '</div>';
    }

    function loadMeasuredReputation(agent) {
        var mount = el('measured-reputation');
        if (!mount) return;
        // Wallet key first; agent_id is the endpoint's other accepted key.
        var key = agent.identity_address || agent.agent_id || '';
        if (!key) return;
        fetchJson(subscoresUrl(key))
            .then(function (data) {
                if (data && typeof data === 'object') {
                    mount.innerHTML = measuredReputationCard(data);
                }
            })
            .catch(function () { /* silent — profile must render without it */ });
    }

    function initProfile() {
        loadProfile();
    }

    document.addEventListener('DOMContentLoaded', function () {
        if (el('agent-list')) initDirectory();
        else if (el('profile-content')) initProfile();
    });
})();
