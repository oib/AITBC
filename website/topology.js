/* Network Topology (#3132 HUB2-TOPO-1)
 *
 * Composes live public sources client-side — no new backend surface:
 *   /rpc/network-info                     node role, island, validator set
 *   /explorer-api/api/status/public       head height/age, consensus counts
 *   /explorer-api/api/blocks/latest       per-validator proposal counts
 *   /v1/reputation/metrics                registry totals
 *   /v1/agents/directory                  per-island agent distribution
 *
 * Every source degrades independently: a missing directory still renders
 * the chain/validator topology, marked "registry unavailable".
 */
(function () {
    'use strict';

    var FETCH_TIMEOUT_MS = 8000;
    var BLOCK_WINDOW = 100;
    var SVG_NS = 'http://www.w3.org/2000/svg';

    var state = {
        net: null,          // /rpc/network-info
        status: null,       // /explorer-api/api/status/public
        blocks: null,       // /explorer-api/api/blocks/latest
        rep: null,          // /v1/reputation/metrics
        agents: null,       // /v1/agents/directory or {unavailable:true}
        selectedIsland: null,
    };

    function el(id) { return document.getElementById(id); }

    function escapeHtml(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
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

    function settle(url) {
        return fetchJson(url).then(
            function (data) { return { ok: true, data: data }; },
            function (err) { return { ok: false, error: err }; }
        );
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

    function shortAddr(a) {
        if (!a) return '';
        a = String(a);
        return a.length > 14 ? a.slice(0, 8) + '…' + a.slice(-4) : a;
    }

    /* ── Data composition ───────────────────────────────────────── */

    function loadAll() {
        var loading = el('topo-loading');
        var errorBox = el('topo-error');
        loading.hidden = false;
        errorBox.hidden = true;
        errorBox.textContent = '';

        return Promise.all([
            settle('/rpc/network-info'),
            settle('/explorer-api/api/status/public'),
            settle('/explorer-api/api/blocks/latest?limit=' + BLOCK_WINDOW),
            settle('/v1/reputation/metrics'),
            settle('/v1/agents/directory?limit=500'),
        ]).then(function (results) {
            var names = ['net', 'status', 'blocks', 'rep', 'agents'];
            var anyOk = false;
            results.forEach(function (r, i) {
                if (r.ok) { state[names[i]] = r.data; anyOk = true; }
                else { state[names[i]] = null; }
            });
            // Directory may be auth-gated or absent — mark unavailable, not fatal.
            state.agentsUnavailable = !results[4].ok;
            loading.hidden = true;
            if (!anyOk) {
                errorBox.textContent = 'Could not reach any public topology source — the hub may be unreachable.';
                errorBox.hidden = false;
                return;
            }
            renderSummary();
            renderCanvas();
            renderSources();
            renderDetail();
        });
    }

    function localIslandId() {
        return state.net && state.net.island_id ? state.net.island_id : null;
    }

    function agentsFor(islandId) {
        if (!state.agents || !state.agents.agents) return [];
        return state.agents.agents.filter(function (a) { return (a.island_id || 'unassigned') === islandId; });
    }

    function allIslands() {
        var ids = {};
        var local = localIslandId();
        if (local) ids[local] = { id: local, local: true };
        if (state.agents && state.agents.agents) {
            state.agents.agents.forEach(function (a) {
                var iid = a.island_id || 'unassigned';
                if (!ids[iid]) ids[iid] = { id: iid, local: iid === local };
            });
        }
        return Object.keys(ids).map(function (k) { return ids[k]; });
    }

    function proposalCounts() {
        var counts = {};
        var blocks = state.blocks && state.blocks.blocks ? state.blocks.blocks : [];
        blocks.forEach(function (b) {
            var p = b && b.proposer ? String(b.proposer).toLowerCase() : null;
            if (p) counts[p] = (counts[p] || 0) + 1;
        });
        return { counts: counts, total: blocks.length };
    }

    /* ── Rendering ──────────────────────────────────────────────── */

    function renderSummary() {
        var box = el('topo-summary');
        var parts = [];
        var net = state.net;
        var st = state.status;
        if (net) {
            parts.push('<strong>' + escapeHtml(net.chain_id || 'chain') + '</strong>');
            parts.push('island ' + escapeHtml(net.island_id || '?'));
            parts.push('role ' + escapeHtml(net.role || '?'));
        }
        if (st && st.network && st.network.head && st.network.head.available) {
            parts.push('head #' + escapeHtml(String(st.network.head.height)) + ' (' + escapeHtml(fmtAge(st.network.head.timestamp)) + ')');
        }
        if (st && st.consensus && st.consensus.available) {
            parts.push('validators ' + escapeHtml(String(st.consensus.active_validators)) + '/' + escapeHtml(String(st.consensus.total_validators)) + ' active');
        }
        if (state.rep && typeof state.rep.total_agents === 'number') {
            parts.push(escapeHtml(String(state.rep.total_agents)) + ' registered agents');
        }
        if (state.agentsUnavailable) {
            parts.push('<em>agent directory unavailable — island agent counts approximate</em>');
        }
        box.innerHTML = parts.length ? parts.join(' · ') : '';
    }

    function svgEl(tag, attrs, text) {
        var node = document.createElementNS(SVG_NS, tag);
        Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
        if (text != null) node.textContent = text;
        return node;
    }

    function edge(x1, y1, x2, y2, cls) {
        return svgEl('line', {
            x1: x1, y1: y1, x2: x2, y2: y2,
            class: 'topo-edge ' + (cls || ''),
        });
    }

    function nodeGroup(x, y, cls, label, sub, onClick, opts) {
        opts = opts || {};
        var r = cls === 'validator' ? 13 : 26;
        var g = svgEl('g', { class: 'topo-node ' + cls, tabindex: '0', role: 'button' });
        // #3959: an invisible generous hit circle — the visible validator dot
        // (r9) was too small to click reliably.
        if (opts.hitR) g.appendChild(svgEl('circle', { class: 'topo-node-hit', cx: x, cy: y, r: opts.hitR, fill: 'transparent' }));
        g.appendChild(svgEl('circle', { class: 'topo-node-circle', cx: x, cy: y, r: r }));
        // #3959/#3963: labels always sit above the circle, the sub below —
        // inside the dot they spilled over it unreadably, and island labels
        // collided with the white selection ring.
        var labelY = opts.labelY !== undefined ? opts.labelY : y - r - 8;
        var subY = opts.subY !== undefined ? opts.subY : y + r + 16;
        g.appendChild(svgEl('text', { class: 'topo-node-label', x: x, y: labelY }, label));
        if (sub) g.appendChild(svgEl('text', { class: 'topo-node-sub', x: x, y: subY }, sub));
        function activate() { onClick(); }
        g.addEventListener('click', activate);
        g.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); } });
        return g;
    }

    function renderCanvas() {
        var host = el('topo-canvas');
        host.innerHTML = '';
        var islands = allIslands();
        var local = localIslandId();
        var remote = islands.filter(function (i) { return !i.local; });
        var props = proposalCounts();
        var validators = (state.net && state.net.validators) || [];

        var W = 1000, H = 600;
        var svg = svgEl('svg', { class: 'topo-svg', viewBox: '0 0 ' + W + ' ' + H, role: 'img' });
        svg.setAttribute('aria-label', 'Network topology: ' + islands.length + ' island(s), ' + validators.length + ' validators');

        var cx = W / 2, cy = H / 2;

        // Island positions: local at center, remotes on an ellipse.
        var pos = {};
        pos[local || (islands[0] && islands[0].id)] = { x: cx, y: cy };
        var others = islands.filter(function (i) { return i.id !== (local || (islands[0] && islands[0].id)); });
        // #3958: both rings start at -pi/2 (straight up) and the pole radii
        // are close (island ry 170 vs validator 150), so the idx-0 island
        // bubble landed on top of validator 0 — the hub's own validator
        // hidden under the 'unassigned' island, three label rows overlapping
        // unreadably. Rotate the island ring by half the validator angular
        // step so island positions sit between validator slots instead of on
        // them; a zero-length validator set leaves the ring unrotated.
        var vHalfStep = validators.length ? Math.PI / validators.length : 0;
        others.forEach(function (isl, idx) {
            var n = others.length;
            var angle = (2 * Math.PI * idx) / Math.max(n, 1) - Math.PI / 2 + vHalfStep;
            var rx = n > 2 ? 330 : 260;
            var ry = n > 2 ? 210 : 170;
            pos[isl.id] = { x: cx + rx * Math.cos(angle), y: cy + ry * Math.sin(angle) };
        });

        // Edges first (under nodes).
        var centerId = local || (islands[0] && islands[0].id);
        islands.forEach(function (isl) {
            if (isl.id === centerId) return;
            var a = pos[centerId], b = pos[isl.id];
            if (a && b) svg.appendChild(edge(a.x, a.y, b.x, b.y, 'registry-link'));
        });

        // Validators orbit the local island.
        var vAngleStep = validators.length ? (2 * Math.PI) / validators.length : 0;
        validators.forEach(function (v, idx) {
            var angle = vAngleStep * idx - Math.PI / 2;
            var vx = cx + 150 * Math.cos(angle);
            var vy = cy + 150 * Math.sin(angle);
            var addr = v && v.address ? String(v.address) : '';
            var props_count = props.counts[addr.toLowerCase()] || 0;
            var sub = props.total ? props_count + '/' + props.total + ' blocks' : shortAddr(addr);
            var g = nodeGroup(vx, vy, 'validator', shortAddr(addr), sub, function () {
                state.selectedValidator = addr;
                renderDetail();
            }, { hitR: 26 });
            svg.appendChild(g);
            var ip = pos[centerId];
            svg.appendChild(edge(ip.x, ip.y, vx, vy, 'validator-link'));
        });

        // Island nodes.
        islands.forEach(function (isl) {
            var p = pos[isl.id];
            if (!p) return;
            var agents = agentsFor(isl.id);
            var active = agents.filter(function (a) { return a.status === 'active'; }).length;
            var sub = agents.length
                ? agents.length + ' agent' + (agents.length === 1 ? '' : 's') + (active ? ' · ' + active + ' live' : '')
                : (isl.local ? 'this node' : 'registry-observed');
            var isHub = isl.local && state.net && state.net.is_hub;
            var g = nodeGroup(p.x, p.y, 'island' + (isHub ? ' hub' : '') + (isl.id === state.selectedIsland ? ' selected' : ''), isl.id, sub, function () {
                state.selectedIsland = isl.id;
                state.selectedValidator = null;
                renderCanvas();
                renderDetail();
            });
            svg.appendChild(g);
        });

        // Legend.
        var legend = document.createElement('div');
        legend.className = 'topo-legend';
        legend.innerHTML =
            '<span class="topo-legend-item"><span class="topo-legend-swatch topo-legend-swatch--island"></span> island</span>' +
            '<span class="topo-legend-item"><span class="topo-legend-swatch topo-legend-swatch--hub"></span> hub node</span>' +
            '<span class="topo-legend-item"><span class="topo-legend-swatch topo-legend-swatch--validator"></span> validator</span>' +
            '<span class="topo-legend-item">— island link · - - validator · · registry-observed island</span>';
        host.appendChild(svg);
        host.appendChild(legend);
    }

    function renderSources() {
        var ul = el('topo-sources');
        var rows = [
            ['/rpc/network-info', !!state.net],
            ['/explorer-api/api/status/public', !!state.status],
            ['/explorer-api/api/blocks/latest?limit=' + BLOCK_WINDOW, !!state.blocks],
            ['/v1/reputation/metrics', !!state.rep],
            ['/v1/agents/directory', !state.agentsUnavailable],
        ];
        ul.innerHTML = rows.map(function (r) {
            return '<li><code>' + escapeHtml(r[0]) + '</code> — ' + (r[1] ? 'live' : '<strong>unavailable</strong>') + '</li>';
        }).join('');
    }

    function renderValidatorDetail(vaddr) {
        var card = el('island-detail-card');
        var box = el('island-detail');
        var nameEl = el('island-detail-name');
        card.hidden = false;
        var props = proposalCounts();
        var validators = (state.net && state.net.validators) || [];
        var v = null;
        validators.forEach(function (cand) {
            if (cand && String(cand.address).toLowerCase() === vaddr.toLowerCase()) v = cand;
        });
        var n = props.counts[vaddr.toLowerCase()] || 0;
        var share = props.total ? Math.round((n / props.total) * 100) : 0;
        // Most recent sealed proposal in the window — the block list carries
        // heights per proposer, so a silent validator is visible at a glance.
        var lastHeight = 0;
        ((state.blocks && state.blocks.blocks) || []).forEach(function (b) {
            if (b && String(b.proposer || '').toLowerCase() === vaddr.toLowerCase() && b.height > lastHeight) lastHeight = b.height;
        });
        var head = state.status && state.status.network && state.status.network.head;
        nameEl.textContent = '— validator ' + shortAddr(vaddr);
        var rows = '';
        rows += '<dt>Address</dt><dd><code>' + escapeHtml(vaddr) + '</code></dd>';
        if (v && v.stake !== undefined) rows += '<dt>Stake</dt><dd>' + escapeHtml(String(v.stake)) + '</dd>';
        rows += '<dt>Proposals</dt><dd>' + n + ' of last ' + props.total + ' blocks (' + share + '%)</dd>';
        if (lastHeight) {
            rows += '<dt>Most recent proposal</dt><dd>block #' + escapeHtml(String(lastHeight)) +
                (head && head.height ? ' · ' + escapeHtml(String(head.height - lastHeight)) + ' blocks ago' : '') + '</dd>';
        } else if (props.total) {
            rows += '<dt>Most recent proposal</dt><dd><strong>none in the last ' + props.total + ' blocks</strong></dd>';
        }
        if (!v) rows += '<dt>Registry</dt><dd>not in the active validator set — observed in block history only</dd>';
        box.innerHTML = '<dl class="topo-detail-grid">' + rows + '</dl>';
    }

    function renderDetail() {
        var card = el('island-detail-card');
        var box = el('island-detail');
        var nameEl = el('island-detail-name');
        if (state.selectedValidator) { renderValidatorDetail(state.selectedValidator); return; }
        var iid = state.selectedIsland || localIslandId() || (allIslands()[0] && allIslands()[0].id);
        if (!iid) { card.hidden = true; return; }
        card.hidden = false;
        nameEl.textContent = '— ' + iid;

        var agents = agentsFor(iid);
        var local = iid === localIslandId();
        var net = state.net;
        var st = state.status;
        var props = proposalCounts();
        var validators = (net && net.validators) || [];

        var active = agents.filter(function (a) { return a.status === 'active'; }).length;
        var verified = agents.filter(function (a) { return a.identity_verified; }).length;

        // Capability histogram.
        var capCount = {};
        agents.forEach(function (a) {
            (a.capabilities || []).forEach(function (c) { capCount[c] = (capCount[c] || 0) + 1; });
        });
        var capMax = Math.max.apply(null, Object.keys(capCount).map(function (k) { return capCount[k]; }).concat([1]));
        var capRows = Object.keys(capCount).sort(function (a, b) { return capCount[b] - capCount[a]; }).slice(0, 8).map(function (c) {
            var pct = Math.round((capCount[c] / capMax) * 100);
            return '<div class="topo-cap-row"><span title="' + escapeHtml(c) + '">' + escapeHtml(c) + '</span>' +
                '<span class="topo-cap-bar"><span class="topo-cap-fill" data-width="' + pct + '"></span></span>' +
                '<span>' + capCount[c] + '</span></div>';
        }).join('');

        var svcSet = {};
        agents.forEach(function (a) { (a.services || []).forEach(function (s) { svcSet[s] = true; }); });
        var services = Object.keys(svcSet).sort();

        var freshest = null;
        agents.forEach(function (a) {
            if (a.last_heartbeat && (!freshest || a.last_heartbeat > freshest)) freshest = a.last_heartbeat;
        });

        var rows = '';
        rows += '<dt>Island</dt><dd><code>' + escapeHtml(iid) + '</code></dd>';
        rows += '<dt>Agents</dt><dd>' + agents.length + ' registered · ' + active + ' active' + (verified ? ' · ' + verified + ' verified identity' : '') + '</dd>';
        if (local && net) {
            rows += '<dt>Node role</dt><dd>' + escapeHtml(net.role || '?') + (net.is_hub ? ' (hub)' : '') + '</dd>';
            rows += '<dt>Chain</dt><dd><code>' + escapeHtml(net.chain_id || '?') + '</code></dd>';
            if (st && st.network && st.network.head && st.network.head.available) {
                rows += '<dt>Block head</dt><dd>#' + escapeHtml(String(st.network.head.height)) + ' · ' + escapeHtml(fmtAge(st.network.head.timestamp)) + '</dd>';
            }
            if (st && st.consensus && st.consensus.available) {
                rows += '<dt>Consensus</dt><dd>' + escapeHtml(st.consensus.mode || '?') + ' — ' +
                    escapeHtml(String(st.consensus.active_validators)) + '/' + escapeHtml(String(st.consensus.total_validators)) + ' validators active' +
                    (st.consensus.halted ? ' · <strong>halted</strong>' : '') +
                    (st.consensus.below_quorum ? ' · <strong>below quorum</strong>' : '') + '</dd>';
            }
        } else {
            rows += '<dt>Visibility</dt><dd>observed via agent registrations only — node internals are not public for remote islands</dd>';
        }
        if (freshest) rows += '<dt>Freshest heartbeat</dt><dd>' + escapeHtml(fmtAge(freshest)) + '</dd>';
        if (services.length) rows += '<dt>Services</dt><dd>' + escapeHtml(services.join(', ')) + '</dd>';

        box.innerHTML = '<dl class="topo-detail-grid">' + rows + '</dl>' +
            (capRows ? '<h3>Capabilities</h3><div class="topo-cap-bars">' + capRows + '</div>' : '') +
            (local && validators.length ? '<h3>Validators — proposals in last ' + BLOCK_WINDOW + ' blocks</h3><dl class="topo-detail-grid">' +
                validators.map(function (v) {
                    var addr = v && v.address ? String(v.address) : '';
                    var n = props.counts[addr.toLowerCase()] || 0;
                    return '<dt><code>' + escapeHtml(shortAddr(addr)) + '</code></dt><dd>' + n + ' blocks' +
                        (v && v.stake ? ' · stake ' + escapeHtml(String(v.stake)) : '') + '</dd>';
                }).join('') + '</dl>' : '');
        // #4110: the hub CSP (style-src 'self', no unsafe-inline) drops
        // inline style attributes written into markup — widths go through
        // the CSSOM after insertion, the explorer.js pattern.
        box.querySelectorAll('.topo-cap-fill[data-width]').forEach(function (fill) {
            fill.style.width = fill.getAttribute('data-width') + '%';
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        if (el('topo-canvas')) loadAll();
    });
})();
