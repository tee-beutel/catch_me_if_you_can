/**
 * Team Dashboard Controller: Fullscreen Leaflet map + 4-tab Bottom Sheet + Powerup Shop + Push + Traccar helper.
 */
import { apiJson, escapeHtml, formatDuration, formatTime, showToast, syncPoll, url } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';
import { createVcdMap, makePinIcon, renderGeofenceLayer } from '../core/map.js';
import { NextbikeLayer } from '../core/nextbike.js';
import { getActivePushSubscription, isIosWithoutStandalone, savePushPreferences, subscribePush, unsubscribePush } from '../core/push.js';
import { SectionDiff } from '../core/state.js';
import { startTimerLoop, updateTimerPhase } from '../core/timer.js';

const cfg = window.TEAM_CTX || {};
const slug = cfg.slug;
const diff = new SectionDiff();

let map = null;
let geofenceGroup = null;
let stopsGroup = null;
let catalogGroup = null;
let overlaysGroup = null;
let ownMarker = null;
let nextbikeLayer = null;
let showAllCatalogStops = false;
let missionPickMode = null; // { purchaseType, minDist }
let missionPickMarker = null;
let missionPickCoords = null;
let latestData = null;
let mapCenteredOnce = false;

function initTabs() {
    const btns = document.querySelectorAll('.team-sheet-tabs .vcd-tab-btn');
    const panels = document.querySelectorAll('.team-sheet-content .vcd-tab-panel');
    btns.forEach((btn) => {
        btn.addEventListener('click', () => {
            const tab = btn.dataset.tab;
            btns.forEach((b) => b.classList.toggle('is-active', b === btn));
            panels.forEach((p) => p.classList.toggle('is-active', p.dataset.tab === tab));
            const sheet = document.getElementById('team-sheet');
            if (sheet.classList.contains('is-collapsed')) sheet.classList.remove('is-collapsed');
        });
    });

    const toggleBtn = document.getElementById('team-sheet-toggle');
    if (toggleBtn) {
        toggleBtn.addEventListener('click', () => {
            const sheet = document.getElementById('team-sheet');
            if (sheet.classList.contains('is-collapsed')) {
                sheet.classList.remove('is-collapsed');
            } else if (sheet.classList.contains('is-expanded')) {
                sheet.classList.remove('is-expanded');
                sheet.classList.add('is-collapsed');
            } else {
                sheet.classList.add('is-expanded');
            }
            setTimeout(() => map && map.invalidateSize(), 200);
        });
    }
}

function renderBanners(d) {
    const box = document.getElementById('team-banners');
    if (!box) return;
    const html = [];

    if (d.gps && d.gps.warning) {
        const cls = d.gps.warning.level === 'danger' ? 'vcd-alert--danger' : 'vcd-alert--warning';
        html.push(`<div class="vcd-alert ${cls}">${escapeHtml(d.gps.warning.message)}</div>`);
    }
    if (d.gps && d.gps.geofence_violations && d.gps.geofence_violations.length) {
        const zones = d.gps.geofence_violations.map((v) => escapeHtml(v.zone_name)).join(', ');
        html.push(`<div class="vcd-alert vcd-alert--danger"><strong>GEOFENCE-ALARM:</strong> Spielfeld verlassen (${zones})! Sofort umkehren.</div>`);
    }
    const alerts = (d.effects && d.effects.incoming_alerts) || [];
    alerts.forEach((al) => {
        if (al.powerup_type === 'force_exit' && !al.acknowledged) {
            html.push(`<div class="vcd-alert vcd-alert--danger">
                <strong>ZWANGSAUSSTIEG durch ${escapeHtml(al.buyer_name)}!</strong><br>
                <small>${escapeHtml(al.note)}</small><br>
                <button class="vcd-btn vcd-btn--sm vcd-btn--orange" data-ack-id="${al.id}">Verstanden / Quittieren</button>
            </div>`);
        } else if (al.powerup_type === 'nextbike_flat_tire') {
            if (al.confirmed_bike === null || al.confirmed_bike === undefined) {
                html.push(`<div class="vcd-alert vcd-alert--danger">
                    <strong>PLATTFUß-PRÜFUNG (${escapeHtml(al.buyer_name)}):</strong> Seid ihr gerade mit einem Leihfahrrad unterwegs?<br>
                    <button class="vcd-btn vcd-btn--sm vcd-btn--orange" data-bike-ack="${al.id}" data-bike-val="1">Ja, wir fahren Fahrrad</button>
                    <button class="vcd-btn vcd-btn--sm vcd-btn--outline" data-bike-ack="${al.id}" data-bike-val="0">Nein</button>
                </div>`);
            } else if (al.confirmed_bike === true && al.station) {
                html.push(`<div class="vcd-alert vcd-alert--warning">
                    <strong>PLATTFUß AKTIV:</strong> Rad innerhalb von ${formatDuration(al.remaining_sec)} an <strong>${escapeHtml(al.station.name)}</strong> (${Math.round(al.station.distance_m)} m) abgeben (+ 5 Min. Sperre).
                </div>`);
            }
        } else if (al.powerup_type === 'bounty') {
            const msg = al.bounty_active_now
                ? `Kopfgeld AKTIV (noch ${formatDuration(al.remaining_sec)})!`
                : `Kopfgeld von ${escapeHtml(al.buyer_name)} — Wertung startet in ${formatDuration(al.starts_in_sec)}.`;
            html.push(`<div class="vcd-alert vcd-alert--warning"><strong>KOPFGELD:</strong> ${msg}</div>`);
        }
    });

    box.innerHTML = html.join('');
    box.querySelectorAll('[data-ack-id]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/team/${slug}/powerups/${btn.dataset.ackId}/ack`, { method: 'POST', body: '{}' });
                showToast('Quittiert.');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });
    box.querySelectorAll('[data-bike-ack]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/team/${slug}/powerups/${btn.dataset.bikeAck}/ack`, {
                    method: 'POST',
                    body: JSON.stringify({ bike_response: btn.dataset.bikeVal === '1' }),
                });
                showToast('Antwort übermittelt.');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });
}

function renderMap(d) {
    if (!map) return;
    if (diff.hasChanged('geofence', d.geofence)) {
        renderGeofenceLayer(geofenceGroup, d.geofence);
    }

    // Own position
    if (d.gps && d.gps.own) {
        const o = d.gps.own;
        const pos = [o.lat, o.lon];
        const color = d.team.role === 'runner' ? '#AEC905' : d.team.role === 'catcher' ? '#EB6502' : '#049EAB';
        const txt = d.team.role === 'runner' ? '#1A272C' : '#FFFFFF';
        if (!ownMarker) {
            ownMarker = L.marker(pos, { icon: makePinIcon(d.team.display_name, color, txt) }).addTo(map);
        } else {
            ownMarker.setLatLng(pos);
            ownMarker.setIcon(makePinIcon(d.team.display_name, color, txt));
        }
        if (!mapCenteredOnce) {
            map.setView(pos, 14);
            mapCenteredOnce = true;
        }
    }

    // Stops for runners
    if (diff.hasChanged('stops_map', { visible: d.visible_stops, radius: d.stop_radius_meters })) {
        stopsGroup.clearLayers();
        (d.visible_stops || []).forEach((st) => {
            const color = st.blocked ? '#C92A2A' : (st.is_bonus ? '#E7D425' : '#049EAB');
            const label = (st.is_bonus ? '★ ' : '') + st.name + (st.blocked ? ' [BAUSTELLE]' : '');
            const m = L.marker([st.lat, st.lon], {
                icon: makePinIcon(label, color, st.is_bonus ? '#1A272C' : '#FFFFFF'),
            }).addTo(stopsGroup);
            m.bindPopup(`<b>${escapeHtml(st.name)}</b><br>Faktor: ${st.factor}×${st.is_bonus ? '<br>Bonushaltestelle (+2)' : ''}${st.blocked ? '<br><b>Gesperrt!</b>' : ''}`);
            L.circle([st.lat, st.lon], {
                radius: d.stop_radius_meters || 100,
                color,
                weight: 1,
                fillOpacity: 0.08,
            }).addTo(stopsGroup);
        });
        if (!mapCenteredOnce && d.visible_stops && d.visible_stops.length) {
            map.setView([d.visible_stops[0].lat, d.visible_stops[0].lon], 13);
            mapCenteredOnce = true;
        }
    }

    // Optional all catalog stops toggle for runners
    catalogGroup.clearLayers();
    if (showAllCatalogStops && d.all_catalog_stops) {
        d.all_catalog_stops.forEach((st) => {
            L.circleMarker([st.lat, st.lon], { radius: 4, color: '#4E8293', fillOpacity: 0.5, weight: 1 })
                .bindPopup(`${escapeHtml(st.name)} (${st.factor}×)`)
                .addTo(catalogGroup);
        });
    }

    // Powerup overlays
    if (diff.hasChanged('overlays', d.effects && d.effects.map_overlays)) {
        overlaysGroup.clearLayers();
        const ov = (d.effects && d.effects.map_overlays) || {};
        (ov.radar_stops || []).forEach((st) => {
            L.marker([st.lat, st.lon], {
                icon: makePinIcon((st.is_bonus ? '★ ' : '📡 ') + st.name, st.is_bonus ? '#E7D425' : '#049EAB', st.is_bonus ? '#1A272C' : '#FFFFFF'),
            }).addTo(overlaysGroup);
        });
        if (ov.catcher_mission) {
            const cm = ov.catcher_mission;
            L.marker([cm.lat, cm.lon], { icon: makePinIcon('🎯 ' + (cm.label || 'Mission'), '#EB6502', '#FFFFFF') }).addTo(overlaysGroup);
            L.circle([cm.lat, cm.lon], { radius: d.stop_radius_meters || 100, color: '#EB6502', weight: 2, fillOpacity: 0.12 }).addTo(overlaysGroup);
        }
        (ov.telemetry_scans || []).forEach((ts) => {
            if (ts.points && ts.points.length) {
                L.polyline(ts.points.map((p) => [p.lat, p.lon]), { color: '#EB6502', weight: 4 }).addTo(overlaysGroup);
                const last = ts.points[ts.points.length - 1];
                L.marker([last.lat, last.lon], {
                    icon: makePinIcon(`${ts.team_name} (${ts.speed_kmh} km/h)`, '#EB6502', '#FFFFFF'),
                }).addTo(overlaysGroup);
            }
        });
        (ov.alliance_catchers || []).forEach((ac) => {
            L.marker([ac.lat, ac.lon], { icon: makePinIcon('Fänger: ' + ac.display_name, '#30667D', '#FFFFFF') }).addTo(overlaysGroup);
        });
        if (ov.admin_location) {
            L.marker([ov.admin_location.lat, ov.admin_location.lon], {
                icon: makePinIcon('SPIELLEITUNG', '#C92A2A', '#FFFFFF'),
            }).addTo(overlaysGroup);
        }
        if (ov.flat_tire_station) {
            const fs = ov.flat_tire_station;
            L.marker([fs.lat, fs.lon], { icon: makePinIcon('🚲 ' + fs.name, '#C92A2A', '#FFFFFF') }).addTo(overlaysGroup);
        }
    }
}

function renderActionsTab(d) {
    const el = document.getElementById('tab-actions');
    if (!el) return;
    if (!diff.hasChanged('actions', {
        role: d.team.role,
        stops: d.visible_stops,
        opp: d.opponents,
        inc: d.incoming_confirmations,
        out: d.outgoing_requests,
        eff: d.effects && d.effects.outgoing,
    })) return;

    const parts = [];
    // Incoming catch confirmations
    if (d.incoming_confirmations && d.incoming_confirmations.length) {
        parts.push('<div class="vcd-alert vcd-alert--warning"><strong>Offene Fang-Gegenbestätigung!</strong>');
        d.incoming_confirmations.forEach((req) => {
            const who = req.team_id === d.team.id ? req.target_team_name : req.team_name;
            parts.push(`<div style="margin-top:6px;">
                Gemeldet von <strong>${escapeHtml(who)}</strong> (${formatTime(req.submitted_at)})<br>
                <button class="vcd-btn vcd-btn--sm vcd-btn--green" data-req-act="${req.id}" data-dec="approve">Fang bestätigen</button>
                <button class="vcd-btn vcd-btn--sm vcd-btn--danger" data-req-act="${req.id}" data-dec="reject">Ablehnen</button>
            </div>`);
        });
        parts.push('</div>');
    }

    // Runner stop claim
    if (d.team.role === 'runner') {
        parts.push('<div class="vcd-card"><h3>Haltestelle erreicht melden</h3>');
        if (!d.visible_stops || !d.visible_stops.length) {
            parts.push('<p>Aktuell keine aktiven Haltestellen.</p>');
        } else {
            parts.push('<div style="display:flex;flex-direction:column;gap:8px;">');
            d.visible_stops.forEach((st) => {
                const badge = st.is_bonus ? '<span class="vcd-badge" style="background:var(--vcd-yellow-green);color:#1A272C;">BONUS +2</span> ' : '';
                const blk = st.blocked ? `<span class="vcd-badge vcd-badge--danger">Baustelle (${formatDuration(st.blocked_remaining_sec)})</span>` : '';
                parts.push(`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;border:1px solid var(--vcd-border);padding:8px;">
                    <div>${badge}<strong>${escapeHtml(st.name)}</strong> <small>(${st.factor}×)</small> ${blk}</div>
                    <button class="vcd-btn vcd-btn--sm vcd-btn--green" ${st.blocked ? 'disabled' : ''} data-claim-stop="${escapeHtml(st.name)}">Melden</button>
                </div>`);
            });
            parts.push('</div>');
        }
        parts.push('</div>');
    }

    // Catcher mission / catch_admin claim shortcuts
    if (d.team.role === 'catcher') {
        const effs = (d.effects && d.effects.outgoing) || [];
        effs.filter((e) => e.powerup_type === 'catcher_stop').forEach((cm) => {
            parts.push(`<div class="vcd-card"><h3>Aktive Fänger-Mission: ${escapeHtml(cm.mission && cm.mission.label)}</h3>
                <p>Restzeit: <strong>${formatDuration(cm.remaining_sec)}</strong></p>
                <button class="vcd-btn vcd-btn--orange" data-claim-mission="${cm.id}">Ziel erreicht melden</button>
            </div>`);
        });
        if (effs.some((e) => e.powerup_type === 'catch_admin')) {
            parts.push(`<div class="vcd-card"><h3>Catch the Admin aktiv</h3>
                <button class="vcd-btn vcd-btn--danger" id="btn-claim-admin-catch">Admin gefangen melden!</button>
            </div>`);
        }
    }

    // Mutual catch report
    if (d.opponents && d.opponents.length) {
        const opts = d.opponents.map((o) => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.display_name)} (${o.role === 'runner' ? 'Läufer' : 'Fänger'})</option>`).join('');
        const label = d.team.role === 'catcher' ? 'Läufer gefangen melden' : 'Gefangen worden melden';
        parts.push(`<div class="vcd-card"><h3>${label}</h3>
            <div style="display:flex;gap:8px;">
                <select id="catch-opponent-select" class="vcd-select">${opts}</select>
                <button class="vcd-btn vcd-btn--orange" id="btn-submit-catch">Melden</button>
            </div>
        </div>`);
    }

    // Outgoing pending requests with Undo
    if (d.outgoing_requests && d.outgoing_requests.length) {
        parts.push('<div class="vcd-card"><h3>Eigene offene Anfragen</h3>');
        d.outgoing_requests.forEach((req) => {
            const what = req.stop_name || req.target_team_name || req.request_type;
            parts.push(`<div style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--vcd-border);">
                <div><strong>${escapeHtml(what)}</strong><br><small>${escapeHtml(req.gps_note)}</small></div>
                <button class="vcd-btn vcd-btn--sm vcd-btn--outline" data-req-act="${req.id}" data-dec="cancel">Rückgängig</button>
            </div>`);
        });
        parts.push('</div>');
    }

    el.innerHTML = parts.join('') || '<p>Warte auf Spielstart oder Rollenzuweisung.</p>';

    el.querySelectorAll('[data-claim-stop]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                const res = await apiJson(`/api/team/${slug}/claim_stop`, {
                    method: 'POST',
                    body: JSON.stringify({ stop_name: btn.dataset.claimStop }),
                });
                showToast(res.auto ? `Sofort bestätigt (+${res.points} Pkt.)!` : (res.gps_note || 'Anfrage gesendet.'));
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });

    el.querySelectorAll('[data-req-act]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/team/${slug}/request/${btn.dataset.reqAct}/action`, {
                    method: 'POST',
                    body: JSON.stringify({ decision: btn.dataset.dec }),
                });
                showToast('Aktion ausgeführt.');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });

    const catchBtn = document.getElementById('btn-submit-catch');
    if (catchBtn) {
        catchBtn.addEventListener('click', async () => {
            const sel = document.getElementById('catch-opponent-select');
            try {
                const res = await apiJson(`/api/team/${slug}/claim_catch`, {
                    method: 'POST',
                    body: JSON.stringify({ other_team_id: sel.value }),
                });
                showToast(res.status === 'approved' ? 'Fang gewertet!' : 'Fang gemeldet — wartet auf Gegenbestätigung.');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    }

    el.querySelectorAll('[data-claim-mission]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                const res = await apiJson(`/api/team/${slug}/powerups/${btn.dataset.claimMission}/claim_mission`, { method: 'POST', body: '{}' });
                showToast(res.status === 'approved' ? `Mission abgeschlossen (+${res.points} Pkt.)!` : (res.gps_note || 'Prüfung läuft.'));
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });

    const adminCatchBtn = document.getElementById('btn-claim-admin-catch');
    if (adminCatchBtn) {
        adminCatchBtn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/team/${slug}/powerups/claim_admin_catch`, { method: 'POST', body: '{}' });
                showToast('Admin-Fang zur Bestätigung gemeldet!');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    }
}

function renderShopTab(d) {
    const el = document.getElementById('tab-shop');
    if (!el) return;
    if (d.team.role !== 'catcher') {
        if (diff.hasChanged('shop_runner', d.team.role)) {
            el.innerHTML = '<div class="vcd-infobox">Der Powerup-Shop steht nur Fänger-Teams zur Verfügung.</div>';
        }
        return;
    }
    if (!diff.hasChanged('shop', { shop: d.shop, eff: d.effects && d.effects.outgoing })) return;

    const s = d.shop;
    if (!s || !s.enabled) {
        el.innerHTML = '<div class="vcd-infobox">Der Powerup-Shop ist derzeit deaktiviert.</div>';
        return;
    }

    const tok = s.tokens;
    const effs = (d.effects && d.effects.outgoing) || [];
    const parts = [];
    parts.push(`<div class="vcd-card" style="background:var(--vcd-petrol-05);border-left:5px solid var(--vcd-orange);">
        <div style="display:flex;justify-content:space-between;align-items:center;">
            <div><strong>Verfügbare Tokens:</strong> <span style="font-size:1.35rem;font-weight:900;color:var(--vcd-orange);">${tok.available}</span></div>
            <div style="font-size:0.85rem;">Nächster Token in: <strong>${tok.next_token_in_sec !== null ? tok.next_token_in_sec + 's' : '—'}</strong></div>
        </div>
    </div>`);

    if (effs.length) {
        parts.push('<div class="vcd-card"><h3>Aktive Effekte</h3>');
        effs.forEach((e) => {
            parts.push(`<div style="padding:4px 0;border-bottom:1px solid var(--vcd-border);">
                <strong>${escapeHtml(e.name)}</strong>
                ${e.target_team_name ? ' → ' + escapeHtml(e.target_team_name) : ''}
                ${e.remaining_sec !== null ? ` <span class="vcd-badge vcd-badge--petrol">${formatDuration(e.remaining_sec)}</span>` : ''}
                ${e.station ? `<br><small>🚲 Rückgabestation: ${escapeHtml(e.station.name)}</small>` : ''}
            </div>`);
        });
        parts.push('</div>');
    }

    const oppRunners = (d.opponents || []).filter((o) => o.role === 'runner');
    const radarStops = s.radar_known_stops || [];

    s.items.filter((it) => it.visible).forEach((it) => {
        const badge = it.can_buy
            ? `<span class="vcd-badge vcd-badge--petrol">${it.needs_token_amount ? `${it.min_tokens}–${it.max_tokens}` : it.cost} Tokens</span>`
            : `<span class="vcd-badge">${escapeHtml(it.disabled_reason || 'Gesperrt')}</span>`;
        parts.push(`<details class="vcd-accordion" data-acc-key="pu_${it.key}">
            <summary>
                <span class="vcd-accordion-title"><span class="vcd-accordion-chevron">▸</span> ${escapeHtml(it.name)}</span>
                <span class="vcd-accordion-meta">${badge}</span>
            </summary>
            <div class="vcd-accordion-body">
                <p style="margin-top:0;">${escapeHtml(it.short_desc)}</p>
                <p style="font-size:0.82rem;color:var(--vcd-text-muted);">Nutzung: ${it.used}/${it.limit || '∞'} | Cooldown: ${it.cooldown_sec}s (${it.cooldown_scope})</p>
                ${it.needs_target_team ? `<div class="vcd-field"><label>Ziel-Läufer</label><select class="vcd-select" data-pu-target="${it.key}">${oppRunners.map((r) => `<option value="${escapeHtml(r.id)}">${escapeHtml(r.display_name)}</option>`).join('')}</select></div>` : ''}
                ${it.needs_target_stop ? `<div class="vcd-field"><label>Haltestelle (aus aktivem Radar)</label><select class="vcd-select" data-pu-stop="${it.key}">${radarStops.map((rs) => `<option value="${escapeHtml(rs.name)}">${escapeHtml(rs.name)}</option>`).join('')}</select></div>` : ''}
                ${it.needs_token_amount ? `<div class="vcd-field"><label>Token-Einsatz (${it.min_tokens}–${it.max_tokens} = 1 Min./Token)</label><input type="number" class="vcd-input" data-pu-tokens="${it.key}" min="${it.min_tokens}" max="${it.max_tokens}" value="${it.min_tokens}"></div>` : ''}
                ${it.needs_custom_coords ? `<div class="vcd-field"><label>Zielname</label><input type="text" class="vcd-input" data-pu-label="${it.key}" placeholder="z. B. Hauptbahnhof Nord"></div>
                    <button class="vcd-btn vcd-btn--sm vcd-btn--outline" data-pick-map="${it.key}">Zielpunkt auf Karte wählen</button>
                    <small id="mission-coords-info" style="display:block;margin:6px 0;"></small>` : ''}
                <button class="vcd-btn vcd-btn--orange" ${it.can_buy ? '' : 'disabled'} data-buy-pu="${it.key}">Kaufen</button>
            </div>
        </details>`);
    });

    el.innerHTML = parts.join('');
    initAccordions(`team_${slug}`, el);

    el.querySelectorAll('[data-pick-map]').forEach((btn) => {
        btn.addEventListener('click', () => {
            missionPickMode = true;
            const sheet = document.getElementById('team-sheet');
            sheet.classList.add('is-collapsed');
            showToast('Klicke jetzt auf die Karte (außerhalb des roten 3-km-Sperrkreises)!');
            if (latestData && latestData.gps && latestData.gps.own) {
                const o = latestData.gps.own;
                if (missionPickMarker) map.removeLayer(missionPickMarker);
                L.circle([o.lat, o.lon], { radius: 3000, color: '#C92A2A', fillOpacity: 0.12 }).addTo(overlaysGroup);
            }
        });
    });

    el.querySelectorAll('[data-buy-pu]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const key = btn.dataset.buyPu;
            const payload = { powerup_type: key };
            const tSel = el.querySelector(`[data-pu-target="${key}"]`);
            if (tSel) payload.target_team_id = tSel.value;
            const sSel = el.querySelector(`[data-pu-stop="${key}"]`);
            if (sSel) payload.target_stop = sSel.value;
            const tokIn = el.querySelector(`[data-pu-tokens="${key}"]`);
            if (tokIn) payload.token_amount = parseInt(tokIn.value, 10);
            const lblIn = el.querySelector(`[data-pu-label="${key}"]`);
            if (lblIn) payload.label = lblIn.value;
            if (key === 'catcher_stop') {
                if (!missionPickCoords) {
                    showToast('Bitte zuerst einen Zielpunkt auf der Karte wählen!', true);
                    return;
                }
                payload.lat = missionPickCoords.lat;
                payload.lon = missionPickCoords.lng;
            }
            try {
                await apiJson(`/api/team/${slug}/powerups/buy`, { method: 'POST', body: JSON.stringify(payload) });
                showToast('Powerup aktiviert!');
                missionPickCoords = null;
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    });
}

function renderStandAndLog(d) {
    const el = document.getElementById('tab-stand');
    if (!el) return;
    if (!diff.hasChanged('stand', { lb: d.leaderboard, logs: d.logs })) return;

    const lbRows = (d.leaderboard || []).map((r, i) => `<tr>
        <td>#${i + 1}</td>
        <td><strong>${escapeHtml(r.display_name)}</strong></td>
        <td>${r.role === 'runner' ? '<span class="vcd-badge vcd-badge--runner">Läufer</span>' : r.role === 'catcher' ? '<span class="vcd-badge vcd-badge--catcher">Fänger</span>' : '—'}</td>
        <td><strong>${r.score}</strong></td>
    </tr>`).join('');

    const logRows = (d.logs || []).map((l) => `<li><strong>${formatTime(l.actual_at)}</strong> — ${escapeHtml(l.description)}</li>`).join('');

    el.innerHTML = `<div class="vcd-card"><h3>Rangliste</h3>
        <table class="vcd-table"><thead><tr><th>#</th><th>Team</th><th>Rolle</th><th>Punkte</th></tr></thead><tbody>${lbRows}</tbody></table>
    </div>
    <div class="vcd-card"><h3>Spielverlauf</h3>
        <ul class="vcd-arrow-list">${logRows || '<li>Noch keine Einträge.</li>'}</ul>
    </div>`;
}

async function pollTeam(force = false) {
    try {
        const res = await syncPoll(`/api/team/${slug}/sync`);
        if (!res.changed && !force) return;
        if (res.data) latestData = res.data;
        if (!latestData) return;
        const d = latestData;

        updateTimerPhase(d.phase);
        const roleBadge = document.getElementById('team-role-badge');
        if (roleBadge) {
            roleBadge.className = 'vcd-badge ' + (d.team.role === 'runner' ? 'vcd-badge--runner' : d.team.role === 'catcher' ? 'vcd-badge--catcher' : '');
            roleBadge.textContent = d.team.role === 'runner' ? 'LÄUFER' : d.team.role === 'catcher' ? 'FÄNGER' : 'OFFEN';
        }
        const scoreBadge = document.getElementById('team-score-badge');
        if (scoreBadge) {
            const me = (d.leaderboard || []).find((x) => x.team_id === d.team.id);
            scoreBadge.textContent = `${me ? me.score : 0} Pkt.`;
        }
        const allStopsBtn = document.getElementById('btn-toggle-all-stops');
        if (allStopsBtn) allStopsBtn.style.display = d.team.role === 'runner' ? 'inline-flex' : 'none';
        const nbBtn = document.getElementById('btn-toggle-nextbike');
        if (nbBtn) nbBtn.style.display = d.nextbike_configured ? 'inline-flex' : 'none';

        renderBanners(d);
        renderMap(d);
        renderActionsTab(d);
        renderShopTab(d);
        renderStandAndLog(d);
    } catch (_) {}
}

function initSetupTab() {
    const iosHint = document.getElementById('ios-pwa-hint');
    if (iosHint && isIosWithoutStandalone()) iosHint.style.display = 'block';

    const btnPushOn = document.getElementById('btn-push-enable');
    const btnPushOff = document.getElementById('btn-push-disable');
    const btnPushSave = document.getElementById('btn-push-save-prefs');
    const btnPushTest = document.getElementById('btn-push-test');

    const collectPrefs = () => {
        const prefs = {};
        document.querySelectorAll('[data-push-pref]').forEach((cb) => {
            prefs[cb.dataset.pushPref] = cb.checked;
        });
        return prefs;
    };

    getActivePushSubscription().then((sub) => {
        const st = document.getElementById('push-status-label');
        if (st) st.textContent = sub ? 'Aktiv' : 'Nicht aktiviert';
    }).catch(() => {});

    if (btnPushOn) btnPushOn.addEventListener('click', async () => {
        try {
            await subscribePush({ teamId: cfg.teamId, preferences: collectPrefs() });
            document.getElementById('push-status-label').textContent = 'Aktiv';
        } catch (err) { showToast(err.message, true); }
    });
    if (btnPushOff) btnPushOff.addEventListener('click', async () => {
        try {
            await unsubscribePush();
            document.getElementById('push-status-label').textContent = 'Nicht aktiviert';
        } catch (err) { showToast(err.message, true); }
    });
    if (btnPushSave) btnPushSave.addEventListener('click', async () => {
        try { await savePushPreferences(collectPrefs()); } catch (err) { showToast(err.message, true); }
    });
    if (btnPushTest) btnPushTest.addEventListener('click', async () => {
        try {
            const res = await apiJson('/api/push/test', { method: 'POST', body: JSON.stringify({ team_id: cfg.teamId }) });
            showToast(res.ok ? 'Test-Push gesendet!' : (res.message || 'Kein Push-Abo.'), !res.ok);
        } catch (err) { showToast(err.message, true); }
    });

    const profileForm = document.getElementById('team-profile-form');
    if (profileForm) {
        profileForm.addEventListener('submit', async (ev) => {
            ev.preventDefault();
            try {
                await apiJson(`/api/team/${slug}/profile`, {
                    method: 'POST',
                    body: JSON.stringify({
                        display_name: document.getElementById('profile-name').value.trim(),
                        pin: document.getElementById('profile-pin').value.trim(),
                    }),
                });
                showToast('Team-Profil gespeichert!');
                pollTeam(true);
            } catch (err) { showToast(err.message, true); }
        });
    }
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions(`team_${slug}`);
    initTabs();
    startTimerLoop();

    map = createVcdMap('team-map');
    geofenceGroup = L.layerGroup().addTo(map);
    stopsGroup = L.layerGroup().addTo(map);
    catalogGroup = L.layerGroup().addTo(map);
    overlaysGroup = L.layerGroup().addTo(map);
    nextbikeLayer = new NextbikeLayer(map);

    map.on('click', (ev) => {
        if (!missionPickMode) return;
        missionPickCoords = ev.latlng;
        missionPickMode = false;
        if (missionPickMarker) map.removeLayer(missionPickMarker);
        missionPickMarker = L.marker(ev.latlng, { icon: makePinIcon('Gewähltes Ziel', '#EB6502', '#FFFFFF') }).addTo(map);
        document.getElementById('team-sheet').classList.remove('is-collapsed');
        const info = document.getElementById('mission-coords-info');
        if (info) info.textContent = `Ziel: ${ev.latlng.lat.toFixed(5)}, ${ev.latlng.lng.toFixed(5)}`;
        showToast('Zielpunkt übernommen!');
    });

    document.getElementById('btn-center-map')?.addEventListener('click', () => {
        if (latestData && latestData.gps && latestData.gps.own) {
            map.setView([latestData.gps.own.lat, latestData.gps.own.lon], 15);
        }
    });
    document.getElementById('btn-toggle-all-stops')?.addEventListener('click', (ev) => {
        showAllCatalogStops = !showAllCatalogStops;
        ev.target.classList.toggle('vcd-btn--green', showAllCatalogStops);
        if (latestData) renderMap(latestData);
    });
    document.getElementById('btn-toggle-nextbike')?.addEventListener('click', async (ev) => {
        const active = await nextbikeLayer.toggle();
        ev.target.classList.toggle('vcd-btn--green', active);
    });

    initSetupTab();
    pollTeam(true);
    setInterval(() => pollTeam(false), 4000);
});
