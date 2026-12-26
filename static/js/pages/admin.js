/**
 * Admin Dispatch Console: AJAX requests approval, live map + team telemetry cards, manual overrides, paginated history + cascading undo.
 */
import { apiJson, escapeHtml, formatTime, showToast, syncPoll, url } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';
import { createVcdMap, makePinIcon, renderGeofenceLayer } from '../core/map.js';
import { NextbikeLayer } from '../core/nextbike.js';
import { subscribePush } from '../core/push.js';
import { SectionDiff } from '../core/state.js';
import { startTimerLoop, updateTimerPhase } from '../core/timer.js';

const adminSlug = window.ADMIN_CTX.adminSlug;
const diff = new SectionDiff();
let map = null;
let geofenceGroup = null;
let stopsGroup = null;
let teamsGroup = null;
let nextbikeLayer = null;
let currentPage = 1;
let mapCenteredOnce = false;

function renderPendingRequests(reqs) {
    const box = document.getElementById('admin-pending-box');
    if (!box) return;
    if (!diff.hasChanged('pending', reqs)) return;
    if (!reqs.length) {
        box.innerHTML = '<strong>Offene Anfragen:</strong> Keine offenen Anfragen.';
        return;
    }
    box.innerHTML = `<strong>Offene Anfragen (${reqs.length}):</strong>` + reqs.map((r) => {
        const badge = r.gps_verified
            ? '<span class="vcd-badge vcd-badge--runner">GPS-Treffer verifiziert</span>'
            : '<span class="vcd-badge vcd-badge--catcher">Manuell prüfen</span>';
        const title = r.request_type === 'stop'
            ? `${escapeHtml(r.team_name)} → Haltestelle "${escapeHtml(r.stop_name)}"`
            : r.request_type === 'catch'
                ? `Fang: ${escapeHtml(r.team_name)} fängt ${escapeHtml(r.target_team_name)}`
                : r.request_type === 'admin_catch'
                    ? `Catch the Admin: ${escapeHtml(r.team_name)}`
                    : `Fänger-Mission: ${escapeHtml(r.team_name)} (${escapeHtml(r.stop_name)})`;
        return `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:8px 0;border-top:1px solid var(--vcd-border);flex-wrap:wrap;">
            <div>${badge} <strong>${title}</strong><br><small>${formatTime(r.submitted_at)} — ${escapeHtml(r.gps_note)}</small></div>
            <div style="display:flex;gap:6px;">
                <button class="vcd-btn vcd-btn--sm vcd-btn--green" data-admin-req="${r.id}" data-dec="approve">Freigeben</button>
                <button class="vcd-btn vcd-btn--sm vcd-btn--danger" data-admin-req="${r.id}" data-dec="reject">Ablehnen</button>
            </div>
        </div>`;
    }).join('');

    box.querySelectorAll('[data-admin-req]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/admin/${adminSlug}/requests/${btn.dataset.adminReq}`, {
                    method: 'POST',
                    body: JSON.stringify({ decision: btn.dataset.dec }),
                });
                showToast('Anfrage bearbeitet.');
                pollAdmin(true);
            } catch (err) { showToast(err.message, true); }
        });
    });
}

function renderMap(d) {
    if (!map) return;
    if (diff.hasChanged('geofence', d.geofence)) renderGeofenceLayer(geofenceGroup, d.geofence);

    if (diff.hasChanged('stops_map', d.active_stops)) {
        stopsGroup.clearLayers();
        (d.active_stops || []).forEach((s) => {
            L.marker([s.lat, s.lon], {
                icon: makePinIcon((s.is_bonus ? '★ ' : '') + s.name, s.is_bonus ? '#E7D425' : '#049EAB', s.is_bonus ? '#1A272C' : '#FFFFFF'),
            }).addTo(stopsGroup);
        });
        if (!mapCenteredOnce && d.active_stops && d.active_stops.length) {
            map.setView([d.active_stops[0].lat, d.active_stops[0].lon], 13);
            mapCenteredOnce = true;
        }
    }

    if (diff.hasChanged('teams_map', { teams: d.teams.map((t) => [t.id, t.role, t.location]), adm: d.admin_location })) {
        teamsGroup.clearLayers();
        (d.teams || []).forEach((t) => {
            if (!t.location || t.deactivated) return;
            const bg = t.role === 'runner' ? '#AEC905' : t.role === 'catcher' ? '#EB6502' : '#4E8293';
            const fg = t.role === 'runner' ? '#1A272C' : '#FFFFFF';
            L.marker([t.location.lat, t.location.lon], { icon: makePinIcon(t.display_name, bg, fg) })
                .bindPopup(`<b>${escapeHtml(t.display_name)}</b><br>Tempo: ${t.location.speed_kmh} km/h<br>Akku: ${t.location.battery_level ?? '—'}%`)
                .addTo(teamsGroup);
        });
        if (d.admin_location) {
            L.marker([d.admin_location.lat, d.admin_location.lon], {
                icon: makePinIcon('ADMIN', '#C92A2A', '#FFFFFF'),
            }).addTo(teamsGroup);
        }
    }
}

function renderTeamsAndSelects(d) {
    const list = document.getElementById('admin-teams-list');
    if (list && diff.hasChanged('teams_cards', d.teams)) {
        list.innerHTML = d.teams.map((t) => {
            const roleCls = t.role === 'runner' ? 'vcd-badge--runner' : t.role === 'catcher' ? 'vcd-badge--catcher' : '';
            const cls = (t.has_open_outage ? ' is-offline' : '') + (t.has_open_violation ? ' is-geofence' : '');
            const locTxt = t.location ? `${t.location.speed_kmh} km/h · Akku ${t.location.battery_level ?? '?'}% · vor ${Math.round(t.location.age_sec)}s` : 'Kein GPS';
            return `<details class="vcd-accordion admin-team-card${cls}" data-acc-key="team_${t.id}">
                <summary>
                    <span class="vcd-accordion-title"><span class="vcd-accordion-chevron">▸</span>
                        <strong>${escapeHtml(t.display_name)}</strong>
                        <span class="vcd-badge ${roleCls}">${escapeHtml(t.role || 'offen')}</span>
                    </span>
                    <span class="vcd-accordion-meta"><strong>${t.score} Pkt.</strong> · ${t.tokens.available || 0} T</span>
                </summary>
                <div class="vcd-accordion-body">
                    <p style="margin-top:0;"><strong>Telemetrie:</strong> ${escapeHtml(locTxt)}</p>
                    <p><strong>Erreichte Haltestellen:</strong> ${t.reached_stops.length ? t.reached_stops.map(escapeHtml).join(', ') : 'Keine'}</p>
                    <p><strong>GPS-Offlinezeiten:</strong> ${t.outages.length} | <strong>Geofence-Verstöße:</strong> ${t.geofence_violations.length}</p>
                    <p><strong>Link:</strong> <a href="${url(t.team_url)}" target="_blank">${escapeHtml(t.team_url)}</a> (PIN: <code>${escapeHtml(t.pin)}</code>)</p>
                </div>
            </details>`;
        }).join('');
        initAccordions('admin', list);
    }

    const linksBox = document.getElementById('admin-secret-links');
    if (linksBox && diff.hasChanged('secret_links', d.teams.map((t) => [t.id, t.display_name, t.pin, t.team_url]))) {
        linksBox.innerHTML = d.teams.map((t) => `<li><strong>${escapeHtml(t.display_name)}</strong> (PIN: <code>${escapeHtml(t.pin)}</code>): <a href="${url(t.team_url)}" target="_blank">${escapeHtml(t.team_url)}</a></li>`).join('');
    }

    // Update manual action selects without breaking selections
    if (diff.hasChanged('manual_opts', { teams: d.teams.map((t) => [t.id, t.display_name]), stops: d.active_stops.map((s) => s.name) })) {
        const teamOpts = d.teams.filter((t) => !t.deactivated).map((t) => `<option value="${escapeHtml(t.id)}">${escapeHtml(t.display_name)}</option>`).join('');
        ['manual-stop-team', 'manual-catch-hunter', 'manual-catch-prey', 'manual-points-team', 'manual-tokens-team'].forEach((id) => {
            const sel = document.getElementById(id);
            if (sel) {
                const prev = sel.value;
                sel.innerHTML = teamOpts;
                if (prev) sel.value = prev;
            }
        });
        const stopSel = document.getElementById('manual-stop-name');
        if (stopSel) {
            const prev = stopSel.value;
            stopSel.innerHTML = d.active_stops.map((s) => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.name)}</option>`).join('');
            if (prev) stopSel.value = prev;
        }
    }
}

function renderHistory(hist) {
    const box = document.getElementById('admin-history-body');
    const pager = document.getElementById('admin-history-pager');
    if (!box || !diff.hasChanged('history', hist)) return;

    box.innerHTML = hist.items.map((h) => `<tr style="${h.is_undone ? 'opacity:0.45;text-decoration:line-through;' : ''}">
        <td>${formatTime(h.actual_at)}</td>
        <td><span class="vcd-badge">${escapeHtml(h.action_type)}</span></td>
        <td>${escapeHtml(h.description)}</td>
        <td>${h.is_undone ? 'Rückgängig' : `<button class="vcd-btn vcd-btn--sm vcd-btn--danger" data-undo-id="${h.id}">Undo</button>`}</td>
    </tr>`).join('') || '<tr><td colspan="4">Keine Einträge.</td></tr>';

    box.querySelectorAll('[data-undo-id]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/admin/${adminSlug}/undo/${btn.dataset.undoId}`, { method: 'POST', body: '{}' });
                showToast('Aktion rückgängig gemacht.');
                pollAdmin(true);
            } catch (err) { showToast(err.message, true); }
        });
    });

    if (pager) {
        pager.innerHTML = `Seite ${hist.page} / ${hist.total_pages} (${hist.total} Einträge) 
            <button class="vcd-btn vcd-btn--sm vcd-btn--outline" ${hist.page <= 1 ? 'disabled' : ''} id="hist-prev">Zurück</button>
            <button class="vcd-btn vcd-btn--sm vcd-btn--outline" ${hist.page >= hist.total_pages ? 'disabled' : ''} id="hist-next">Weiter</button>`;
        document.getElementById('hist-prev')?.addEventListener('click', () => { currentPage = Math.max(1, currentPage - 1); pollAdmin(true); });
        document.getElementById('hist-next')?.addEventListener('click', () => { currentPage = Math.min(hist.total_pages, currentPage + 1); pollAdmin(true); });
    }
}

async function pollAdmin(force = false) {
    try {
        const res = await syncPoll(`/api/admin/${adminSlug}/sync?page=${currentPage}`);
        if (!res.changed && !force) return;
        if (!res.data) return;
        const d = res.data;
        updateTimerPhase(d.phase);
        renderPendingRequests(d.pending_requests);
        renderMap(d);
        renderTeamsAndSelects(d);
        renderHistory(d.history);
    } catch (_) {}
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions('admin');
    startTimerLoop();

    map = createVcdMap('admin-map');
    geofenceGroup = L.layerGroup().addTo(map);
    stopsGroup = L.layerGroup().addTo(map);
    teamsGroup = L.layerGroup().addTo(map);
    nextbikeLayer = new NextbikeLayer(map);

    document.getElementById('btn-admin-nextbike')?.addEventListener('click', async (ev) => {
        const active = await nextbikeLayer.toggle();
        ev.target.classList.toggle('vcd-btn--green', active);
    });
    document.getElementById('btn-admin-push')?.addEventListener('click', async () => {
        try { await subscribePush({ isAdmin: true, adminSlug }); } catch (err) { showToast(err.message, true); }
    });
    document.getElementById('btn-draw-stops')?.addEventListener('click', async () => {
        try {
            await apiJson(`/api/admin/${adminSlug}/draw_stops`, { method: 'POST', body: JSON.stringify({ clear_history: false }) });
            showToast('Haltestellen ausgelost!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });
    document.getElementById('btn-halftime-swap')?.addEventListener('click', async () => {
        try {
            await apiJson(`/api/admin/${adminSlug}/halftime_swap`, { method: 'POST', body: '{}' });
            showToast('Halbzeit-Swap ausgeführt!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('form-manual-stop')?.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        try {
            await apiJson(`/api/admin/${adminSlug}/manual_stop`, {
                method: 'POST',
                body: JSON.stringify({
                    team_id: document.getElementById('manual-stop-team').value,
                    stop_name: document.getElementById('manual-stop-name').value,
                }),
            });
            showToast('Haltestelle manuell gutgeschrieben!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('form-manual-catch')?.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        try {
            await apiJson(`/api/admin/${adminSlug}/manual_catch`, {
                method: 'POST',
                body: JSON.stringify({
                    hunter_id: document.getElementById('manual-catch-hunter').value,
                    prey_id: document.getElementById('manual-catch-prey').value,
                }),
            });
            showToast('Fang manuell gewertet!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('form-manual-points')?.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        try {
            await apiJson(`/api/admin/${adminSlug}/manual_points`, {
                method: 'POST',
                body: JSON.stringify({
                    team_id: document.getElementById('manual-points-team').value,
                    points: parseFloat(document.getElementById('manual-points-val').value),
                    reason: document.getElementById('manual-points-reason').value,
                }),
            });
            showToast('Punktekorrektur verbucht!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('form-manual-tokens')?.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        try {
            await apiJson(`/api/admin/${adminSlug}/manual_tokens`, {
                method: 'POST',
                body: JSON.stringify({
                    team_id: document.getElementById('manual-tokens-team').value,
                    amount: parseInt(document.getElementById('manual-tokens-val').value, 10),
                    reason: document.getElementById('manual-tokens-reason').value,
                }),
            });
            showToast('Tokens angepasst!');
            pollAdmin(true);
        } catch (err) { showToast(err.message, true); }
    });

    pollAdmin(true);
    setInterval(() => pollAdmin(false), 4000);
});
