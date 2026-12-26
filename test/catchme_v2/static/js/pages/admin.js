import {
    apiFetchJson,
    copyTextToClipboard,
    escapeHtml,
    formatClock,
    formatStopPoints,
    formatTimeAgo,
    showToast,
} from '../core/api.js';
import { createGameTimer } from '../core/timer.js';
import { attachNextbikeControl } from '../core/nextbike.js';

const cfg = window.__ADMIN_CONFIG__;
const adminSlug = cfg.adminSlug;
const baseStopPoints = cfg.pointsStopReached;

let allStopsData = [];
let lastTeamLocations = [];
let allActionLogs = cfg.initialLogs || [];
let currentHistoryPage = 1;
const PAGE_SIZE = 20;

const timer = createGameTimer({
    elementId: 'admin-timer',
    serverNowIso: cfg.nowTime,
    startIso: cfg.startTime,
    endIso: cfg.endTime,
    midIso: cfg.midTime,
    enableSwap: cfg.enableSwap,
    onTick: () => {
        if (lastTeamLocations.length > 0) renderTeamMap(lastTeamLocations);
    },
});

// --- LIVE MAP ---
const map = L.map('admin-map').setView([52.2649, 10.5264], 12);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(map);
const stopsLayer = L.layerGroup().addTo(map);
const teamsLayer = L.layerGroup().addTo(map);
const geofenceLayer = L.layerGroup().addTo(map);
const stopMarkers = {};
const teamMarkers = {};
let adminSelfMarker = null;

if (cfg.nextbikeEnabled) {
    attachNextbikeControl({
        map,
        queryString: `admin_slug=${encodeURIComponent(adminSlug)}`,
        storageKey: 'catchme_admin_nextbike_layer',
    });
}

function renderGeofences(outer, exclusion) {
    geofenceLayer.clearLayers();
    if (Array.isArray(outer) && outer.length >= 3) {
        L.polygon(outer, { color: '#EB6502', weight: 3, fill: false }).bindTooltip('Spielfeldbegrenzung', { sticky: true }).addTo(geofenceLayer);
    }
    if (Array.isArray(exclusion)) {
        exclusion.forEach(z => {
            if (Array.isArray(z) && z.length >= 3) {
                L.polygon(z, { color: '#C81E1E', weight: 2, fillColor: 'url(#red-hatch)', fillOpacity: 1 }).bindTooltip('Sperrzone', { sticky: true }).addTo(geofenceLayer);
            }
        });
    }
}

function renderStopsMap(activeStops, bonusStops) {
    const activeSet = new Set(activeStops || []);
    const bonusSet = new Set(bonusStops || []);

    allStopsData.forEach(stop => {
        const isActive = activeSet.has(stop.name);
        const isBonus = isActive && bonusSet.has(stop.name);
        const popup = `<b>${escapeHtml(stop.name)}</b><br>Wertigkeit: ${formatStopPoints(stop.factor, baseStopPoints)}${isBonus ? '<br><b style="color:#e11d48;">🎁 Bonushaltestelle</b>' : ''}`;

        if (stopMarkers[stop.name] && stopMarkers[stop.name]._a === isActive && stopMarkers[stop.name]._b === isBonus) {
            stopMarkers[stop.name].setPopupContent(popup);
            return;
        }
        if (stopMarkers[stop.name]) stopsLayer.removeLayer(stopMarkers[stop.name]);

        let m;
        if (isActive) {
            let opts = {};
            if (isBonus) {
                opts.icon = L.divIcon({
                    className: 'custom-bonus-stop-icon',
                    html: '<div class="map-pin-round" style="background:#e11d48;width:28px;height:28px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;font-size:14px;animation:pulse-bonus 1.5s infinite;">🎁</div>',
                    iconSize: [34, 34], iconAnchor: [17, 17],
                });
            } else if (stop.factor > 1) {
                opts.icon = L.divIcon({
                    className: 'custom-factor-icon',
                    html: '<div class="map-pin-round" style="background:#EB6502;width:24px;height:24px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:12px;">⭐</div>',
                    iconSize: [30, 30], iconAnchor: [15, 15],
                });
            } else if (stop.factor < 1) {
                opts.icon = L.divIcon({
                    className: 'custom-factor-icon',
                    html: '<div class="map-pin-round" style="background:#4E8293;width:24px;height:24px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;">⚠️</div>',
                    iconSize: [30, 30], iconAnchor: [15, 15],
                });
            }
            m = L.marker([stop.lat, stop.lon], opts).bindPopup(popup);
        } else {
            const col = stop.factor > 1 ? '#EB6502' : (stop.factor < 1 ? '#30667D' : '#9AA5B1');
            m = L.circleMarker([stop.lat, stop.lon], { color: col, fillColor: col, fillOpacity: 0.45, radius: 4, weight: 1 }).bindPopup(popup);
        }
        m._a = isActive;
        m._b = isBonus;
        m.addTo(stopsLayer);
        stopMarkers[stop.name] = m;
    });
}

function renderTeamMap(locations) {
    const nowMs = timer.getNowMs();
    const seen = new Set();

    (locations || []).forEach(team => {
        const key = String(team.id);
        seen.add(key);
        const bg = team.role === 'fänger' ? '#EB6502' : (team.role === 'läufer' ? '#AEC905' : '#4E8293');
        const diffSec = Math.max(0, Math.floor((nowMs - team.updated_at * 1000) / 1000));
        const timeAgo = formatTimeAgo(team.updated_at, nowMs);

        const icon = L.divIcon({
            className: 'custom-team-icon',
            html: `<div class="map-pin-round" style="background:${bg};width:20px;height:20px;border:3px solid #1F2933;box-shadow:0 0 6px rgba(0,0,0,0.6);"></div>`,
            iconSize: [26, 26], iconAnchor: [13, 13],
        });

        const spd = team.speed != null ? `${(team.speed * 3.6).toFixed(1)} km/h` : 'k. A.';
        const batt = team.batteryLevel != null ? `${Number(team.batteryLevel).toFixed(0)} %${team.charge ? ' (lädt)' : ''}` : 'k. A.';
        const acc = team.accuracy != null ? `${Number(team.accuracy).toFixed(1)} m` : 'k. A.';
        const popup = `
            <div style="min-width:165px;">
                <b>${escapeHtml(team.name)}</b> <span class="badge role-${escapeHtml(team.role)}">${escapeHtml(team.role)}</span>
                <div style="margin-top:6px;font-size:0.84em;color:#52606D;">
                    GPS: <b style="color:${diffSec > 120 ? '#C81E1E' : '#2F7D32'};">${timeAgo}</b><br>
                    Akku: <b>${batt}</b> · Geschw.: <b>${spd}</b><br>
                    Genauigkeit: <b>${acc}</b>
                </div>
            </div>
        `;
        if (teamMarkers[key]) {
            teamMarkers[key].setLatLng([team.lat, team.lon]).setIcon(icon).setPopupContent(popup);
        } else {
            teamMarkers[key] = L.marker([team.lat, team.lon], { icon, zIndexOffset: 1000 }).bindPopup(popup).addTo(teamsLayer);
        }
    });

    Object.keys(teamMarkers).forEach(k => {
        if (!seen.has(k)) {
            teamsLayer.removeLayer(teamMarkers[k]);
            delete teamMarkers[k];
        }
    });
}

function renderAdminSelfMarker(admLoc) {
    if (!admLoc) {
        if (adminSelfMarker) { map.removeLayer(adminSelfMarker); adminSelfMarker = null; }
        return;
    }
    const icon = L.divIcon({
        className: 'custom-admin-icon',
        html: '<div class="map-pin-round" style="background:#f59e0b;width:26px;height:26px;border:3px solid #78350f;display:flex;align-items:center;justify-content:center;font-size:14px;">👑</div>',
        iconSize: [32, 32], iconAnchor: [16, 16],
    });
    const popup = `<b>👑 Admin-Standort</b><br>Signal: ${formatClock(admLoc.updated_at * 1000)}`;
    if (adminSelfMarker) adminSelfMarker.setLatLng([admLoc.lat, admLoc.lon]).setPopupContent(popup);
    else adminSelfMarker = L.marker([admLoc.lat, admLoc.lon], { icon, zIndexOffset: 2000 }).bindPopup(popup).addTo(map);
}

// --- UI RENDERER (Anfragen, Rangliste mit sauberer Punkteaufschlüsselung, Historie) ---
function renderPending(requests) {
    const countEl = document.getElementById('pending-count');
    const listEl = document.getElementById('pending-list');
    if (countEl) countEl.textContent = String((requests || []).length);
    if (!listEl) return;

    if (!requests || requests.length === 0) {
        listEl.innerHTML = '<div style="color:var(--vcd-ink-muted);font-style:italic;">Keine offenen Anfragen vorhanden.</div>';
        return;
    }

    listEl.innerHTML = requests.map(req => {
        let badges = '';
        if (req.is_late) badges += '<span class="badge badge-catcher" style="margin-right:4px;">Nachtrag</span>';
        if (req.gps_check_until) badges += '<span class="badge badge-petrol" style="margin-right:4px;">⏳ 1-Min. GPS-Check</span>';
        if (req.detected_actual_timestamp) {
            badges += `<span class="badge badge-ok" style="margin-right:4px;">✓ GPS vor Ort (${formatClock(req.detected_actual_timestamp)})</span>`;
        }
        let text = '';
        if (req.type === 'stop') {
            text = `Team <b>${escapeHtml(req.team_name || req.team)}</b> meldet Haltestelle <b>${escapeHtml(req.stop)}</b>${req.is_catcher_mission ? ' (Fänger-Mission)' : ''}.`;
        } else if (req.type === 'admin_catch') {
            text = `👑 <b>Admin-Fang</b> gemeldet von <b>${escapeHtml(req.hunter_name || req.team_name)}</b>.`;
        } else {
            text = `Meldung von <b>${escapeHtml(req.reporter_name)}</b>: <b>${escapeHtml(req.hunter_name)}</b> fängt <b>${escapeHtml(req.prey_name)}</b>.`;
        }
        return `
            <div class="admin-req-item">
                <div>${badges}${text}</div>
                <div style="display:flex;gap:6px;">
                    <button type="button" class="btn btn-sm btn-green" data-resolve-id="${escapeHtml(req.id)}" data-resolve-act="approve">Bestätigen</button>
                    <button type="button" class="btn btn-sm btn-neutral" data-resolve-id="${escapeHtml(req.id)}" data-resolve-act="reject">Ablehnen</button>
                </div>
            </div>
        `;
    }).join('');
}

function renderLeaderboard(board, namesMap, phase, enableSwap, rolesSwapped) {
    const container = document.getElementById('admin-leaderboard-list');
    if (!container) return;

    const openDetails = new Set();
    container.querySelectorAll('details[data-det-key][open]').forEach(d => openDetails.add(d.dataset.detKey));

    container.innerHTML = (board || []).map((entry, idx) => {
        const cardCls = entry.role === 'fänger' ? 'is-catcher' : (entry.role === 'läufer' ? 'is-runner' : '');
        const b = entry.score_breakdown || {};
        const chips = [];
        if (b.stops) chips.push(`<span class="score-chip">Haltestellen: ${b.stops}</span>`);
        if (b.stop_bonus) chips.push(`<span class="score-chip score-chip--bonus">🎁 Bonus-Hst.: +${b.stop_bonus}</span>`);
        if (b.catcher_mission) chips.push(`<span class="score-chip score-chip--bonus">🎯 Mission: +${b.catcher_mission}</span>`);
        if (b.catch_hunter) chips.push(`<span class="score-chip">Fänge: +${b.catch_hunter}</span>`);
        if (b.catch_prey) chips.push(`<span class="score-chip">Gefangen: ${b.catch_prey}</span>`);
        if (b.bounty_reward) chips.push(`<span class="score-chip score-chip--bonus">Kopfgeld: +${b.bounty_reward}</span>`);
        if (b.admin_catch_reward) chips.push(`<span class="score-chip score-chip--bonus">👑 Admin-Fang: +${b.admin_catch_reward}</span>`);
        if (b.manual_adjustment) chips.push(`<span class="score-chip score-chip--manual">Manuell: ${b.manual_adjustment > 0 ? '+' : ''}${b.manual_adjustment}</span>`);

        const nextHint = enableSwap && ['pre_game', 'game'].includes(phase) && !rolesSwapped && !entry.deactivated && entry.next_role !== 'keine'
            ? `<span style="font-size:0.78rem;color:var(--vcd-ink-muted);">(danach: ${escapeHtml(entry.next_role)})</span>` : '';

        const activePu = (entry.active_powerups || []).map(p => `<span class="badge badge-petrol" style="margin-right:4px;">⚡ ${escapeHtml(p.name)}</span>`).join('');
        const caughtStr = (entry.caught || []).map(c => escapeHtml(namesMap?.[c] || c)).join(', ') || '<i>—</i>';
        const caughtByStr = (entry.caught_by || []).map(c => escapeHtml(namesMap?.[c] || c)).join(', ') || '<i>—</i>';
        const stopsStr = (entry.stops || []).map(escapeHtml).join(', ') || '<i>—</i>';

        let offHtml = '';
        if (entry.offline_warnings?.length) {
            const dk = `${entry.id}_off`;
            offHtml = `<details class="vcd-accordion vcd-accordion--orange" style="margin-top:8px;" data-det-key="${dk}" ${openDetails.has(dk) ? 'open' : ''}>
                <summary>⚠️ Offlinezeiten (${Math.round((entry.total_offline_seconds || 0) / 60)} Min.)</summary>
                <div class="vcd-accordion-body" style="padding:10px 14px;font-size:0.84rem;">
                    ${entry.offline_warnings.map(w => `<div>Ab ${escapeHtml(w.start_time_str)} Uhr → ${w.end_time_str ? escapeHtml(w.end_time_str) + ' Uhr' : '<b style="color:var(--vcd-orange);">aktiv</b>'}</div>`).join('')}
                </div>
            </details>`;
        }

        let violHtml = '';
        if (entry.geofence_violations?.length) {
            const dk = `${entry.id}_viol`;
            violHtml = `<details class="vcd-accordion vcd-accordion--danger" style="margin-top:8px;" data-det-key="${dk}" ${openDetails.has(dk) ? 'open' : ''}>
                <summary>🚨 Spielfeldverstöße (${Math.round((entry.total_violation_seconds || 0) / 60)} Min.)</summary>
                <div class="vcd-accordion-body" style="padding:10px 14px;font-size:0.84rem;">
                    ${entry.geofence_violations.map(w => `<div>Ab ${escapeHtml(w.start_time_str)} Uhr → ${w.end_time_str ? escapeHtml(w.end_time_str) + ' Uhr' : '<b style="color:var(--vcd-danger);">aktiv</b>'}</div>`).join('')}
                </div>
            </details>`;
        }

        const detKey = `${entry.id}_det`;
        return `
            <div class="admin-team-card ${cardCls}">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                    <div style="font-family:var(--font-slab);font-size:1.08rem;color:var(--vcd-petrol-dark);">
                        <b>${idx + 1}. ${escapeHtml(entry.display_name)}</b>
                        ${entry.deactivated ? '<span class="badge badge-danger">Deaktiviert</span>' : ''}
                        <span class="badge role-${escapeHtml(entry.role)}" style="margin-left:4px;">${escapeHtml(entry.role)}</span>
                        <span class="badge badge-token">🪙 ${entry.tokens ?? 0} T</span>
                        ${nextHint}
                    </div>
                    <div style="font-weight:900;font-size:1.2rem;color:var(--vcd-petrol);">${entry.score} Pkt.</div>
                </div>
                ${chips.length ? `<div class="score-breakdown-bar">${chips.join('')}</div>` : ''}
                ${activePu ? `<div style="margin:6px 0;">${activePu}</div>` : ''}
                <details class="vcd-accordion" style="margin-top:8px;margin-bottom:0;" data-det-key="${detKey}" ${openDetails.has(detKey) ? 'open' : ''}>
                    <summary style="padding:8px 12px;font-size:0.84rem;">Details (Haltestellen, Fänge &amp; GPS)</summary>
                    <div class="vcd-accordion-body" style="padding:10px 12px;font-size:0.85rem;line-height:1.55;">
                        <div><b>Haltestellen:</b> ${stopsStr}</div>
                        <div><b>Gefangen:</b> ${caughtStr} · <b>Gefangen von:</b> ${caughtByStr}</div>
                        ${entry.telemetry ? `<div style="margin-top:4px;color:var(--vcd-ink-muted);">GPS: Akku ${entry.telemetry.batteryLevel != null ? Number(entry.telemetry.batteryLevel).toFixed(0) + '%' : 'k.A.'} · Genauigkeit ${entry.telemetry.accuracy != null ? Number(entry.telemetry.accuracy).toFixed(1) + 'm' : 'k.A.'}</div>` : ''}
                    </div>
                </details>
                ${offHtml}${violHtml}
            </div>
        `;
    }).join('');
}

function renderHistory(logs) {
    if (logs) allActionLogs = logs;
    const tbody = document.getElementById('history-table-body');
    if (!tbody) return;

    const filtered = allActionLogs.filter(l => !['role_change', 'gps_warning'].includes(l.type));
    const total = filtered.length;
    const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    currentHistoryPage = Math.max(1, Math.min(currentHistoryPage, totalPages));

    const countEl = document.getElementById('history-total-count');
    if (countEl) countEl.textContent = `${total} Einträge`;

    if (total === 0) {
        tbody.innerHTML = '<tr><td colspan="2" style="text-align:center;color:var(--vcd-ink-muted);">Noch keine Aktionen verzeichnet.</td></tr>';
        return;
    }

    const start = (currentHistoryPage - 1) * PAGE_SIZE;
    const pageItems = filtered.slice(start, start + PAGE_SIZE);
    tbody.innerHTML = pageItems.map(log => {
        const isActual = Boolean(log.actual_timestamp);
        const tsStr = formatClock(log.actual_timestamp || log.timestamp);
        const canUndo = !['system', 'bonus_points', 'bounty_reward'].includes(log.type);
        return `
            <tr>
                <td>
                    <div>${escapeHtml(log.desc)}</div>
                    <div style="font-size:0.8rem;color:${isActual ? 'var(--vcd-success)' : 'var(--vcd-ink-muted)'};font-weight:700;margin-top:2px;">
                        ${escapeHtml(tsStr)}${log.auto_approved ? ' · GPS Auto-Freigabe' : ''}
                    </div>
                </td>
                <td style="width:130px;text-align:right;">
                    ${canUndo ? `<button type="button" class="btn btn-sm btn-orange" data-undo-action="${escapeHtml(log.id)}">Rückgängig</button>` : ''}
                </td>
            </tr>
        `;
    }).join('');

    const infoEl = document.getElementById('history-page-info');
    if (infoEl) infoEl.textContent = `Seite ${currentHistoryPage} / ${totalPages}`;
    const prevBtn = document.getElementById('btn-history-prev');
    const nextBtn = document.getElementById('btn-history-next');
    if (prevBtn) prevBtn.disabled = currentHistoryPage <= 1;
    if (nextBtn) nextBtn.disabled = currentHistoryPage >= totalPages;
}

function updateActiveStopsDropdown(activeStops) {
    const sel = document.getElementById('assign-stop-select');
    if (!sel || document.activeElement === sel) return;
    const cur = sel.value;
    const sorted = [...(activeStops || [])].sort();
    sel.innerHTML = sorted.length
        ? sorted.map(n => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join('')
        : '<option value="">-- Keine aktiven Haltestellen --</option>';
    if (cur && sorted.includes(cur)) sel.value = cur;
}

async function pollAdminData() {
    const { ok, data } = await apiFetchJson(`/api/admin_data/${encodeURIComponent(adminSlug)}`);
    if (!ok || !data?.success) return;

    if (data.now_time) timer.syncServerNow(data.now_time);
    renderPending(data.pending_requests);
    renderHistory(data.action_log);
    renderStopsMap(data.active_stops, data.bonus_stops);
    updateActiveStopsDropdown(data.active_stops);
    lastTeamLocations = data.team_locations || [];
    renderTeamMap(lastTeamLocations);
    renderAdminSelfMarker(data.admin_location);
    renderGeofences(data.geofence_outer, data.geofence_exclusion);
    renderLeaderboard(data.leaderboard, data.team_names_map, data.phase, data.enable_swap, data.roles_swapped);
}

// Initial alle Haltestellen für die Karte laden
(async () => {
    const { ok, data } = await apiFetchJson(`/api/all_stops?admin_slug=${encodeURIComponent(adminSlug)}`);
    if (ok && Array.isArray(data)) {
        allStopsData = data;
        const bounds = data.map(s => [s.lat, s.lon]);
        if (bounds.length) map.fitBounds(bounds, { padding: [30, 30] });
    }
    await pollAdminData();
    setInterval(pollAdminData, 5000);
})();

// --- EVENT-HANDLER (Alle Aktionen ohne Seiten-Reload) ---
document.addEventListener('click', async e => {
    const resBtn = e.target.closest('[data-resolve-id]');
    if (resBtn) {
        const { ok, data } = await apiFetchJson('/api/resolve_request', {
            method: 'POST',
            body: { admin_slug: adminSlug, id: resBtn.dataset.resolveId, action: resBtn.dataset.resolveAct },
        });
        if (ok && data?.success) {
            showToast(resBtn.dataset.resolveAct === 'approve' ? 'Anfrage bestätigt.' : 'Anfrage abgelehnt.', 'ok');
            pollAdminData();
        } else {
            showToast(data?.error || 'Fehler.', 'err');
        }
        return;
    }

    const undoBtn = e.target.closest('[data-undo-action]');
    if (undoBtn) {
        if (!confirm('Aktion inkl. zugehöriger Punkte-Buchungen wirklich rückgängig machen?')) return;
        const { ok, data } = await apiFetchJson('/api/undo_action', {
            method: 'POST',
            body: { admin_slug: adminSlug, id: undoBtn.dataset.undoAction },
        });
        if (ok && data?.success) { showToast('Aktion rückgängig gemacht.', 'ok'); pollAdminData(); }
        else showToast(data?.error || 'Fehler.', 'err');
        return;
    }

    const copyBtn = e.target.closest('[data-copy-target]');
    if (copyBtn) {
        const input = document.getElementById(copyBtn.dataset.copyTarget);
        if (input && await copyTextToClipboard(input.value)) {
            showToast('Zugangslink kopiert.', 'ok', 2000);
        }
    }
});

document.getElementById('btn-history-prev')?.addEventListener('click', () => { currentHistoryPage--; renderHistory(); });
document.getElementById('btn-history-next')?.addEventListener('click', () => { currentHistoryPage++; renderHistory(); });

document.getElementById('btn-manual-stop')?.addEventListener('click', async () => {
    const stop = document.getElementById('assign-stop-select')?.value;
    const teamId = document.getElementById('assign-team-select')?.value;
    if (!stop) { showToast('Bitte Haltestelle wählen.', 'warn'); return; }
    if (!confirm(`Haltestelle "${stop}" wirklich austauschen${teamId ? ' und zuweisen' : ' (neutral)'}?`)) return;
    const { ok, data } = await apiFetchJson('/api/toggle', {
        method: 'POST',
        body: { admin_slug: adminSlug, name: stop, team_id: teamId },
    });
    if (ok && data?.success) { showToast('Haltestelle aktualisiert.', 'ok'); pollAdminData(); }
    else showToast(data?.error || 'Fehler.', 'err');
});

document.getElementById('btn-manual-catch')?.addEventListener('click', async () => {
    const hunter = document.getElementById('hunter-select')?.value;
    const prey = document.getElementById('prey-select')?.value;
    if (!hunter || !prey || hunter === prey) { showToast('Bitte zwei unterschiedliche Teams wählen.', 'warn'); return; }
    if (!confirm('Fang wirklich manuell eintragen?')) return;
    const { ok, data } = await apiFetchJson('/api/catch_team', {
        method: 'POST',
        body: { admin_slug: adminSlug, hunter, prey },
    });
    if (ok && data?.success) { showToast('Fang eingetragen.', 'ok'); pollAdminData(); }
    else showToast(data?.error || 'Fehler.', 'err');
});

document.getElementById('btn-manual-points')?.addEventListener('click', async () => {
    const teamId = document.getElementById('manual-points-team')?.value;
    const pts = parseFloat(document.getElementById('manual-points-value')?.value || '0');
    const reason = (document.getElementById('manual-points-reason')?.value || '').trim();
    if (!pts || Number.isNaN(pts)) { showToast('Bitte eine Punktzahl ungleich 0 eingeben.', 'warn'); return; }
    const { ok, data } = await apiFetchJson('/api/add_manual_points', {
        method: 'POST',
        body: { admin_slug: adminSlug, team_id: teamId, points: pts, reason },
    });
    if (ok && data?.success) {
        showToast('Manuelle Punktekorrektur gebucht.', 'ok');
        document.getElementById('manual-points-value').value = '0';
        document.getElementById('manual-points-reason').value = '';
        pollAdminData();
    } else {
        showToast(data?.error || 'Fehler.', 'err');
    }
});

renderHistory(allActionLogs);
