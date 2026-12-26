import {
    apiFetchJson,
    apiUrl,
    escapeHtml,
    formatClock,
    formatCountdownSec,
    formatStopPoints,
    formatTimeAgo,
    haversineMeters,
    showToast,
} from '../core/api.js';
import { createGameTimer } from '../core/timer.js';
import { attachNextbikeControl } from '../core/nextbike.js';
import { initTeamWebPush } from '../core/push.js';

const cfg = window.__TEAM_CONFIG__;
const teamSlug = cfg.slug;
const teamId = cfg.teamId;
const teamName = cfg.teamName;
const currentRole = cfg.role;
const currentPhase = cfg.phase;
const baseStopPoints = cfg.pointsStopReached;

let cachedVisibleLocations = [];
let cachedBlockedStops = {};
let cachedTelemetryScans = {};
let cachedActiveCatcherMission = null;
let cachedRadarStops = [];
let allStopsCache = null;
let lastActiveStopNames = new Set();
let showAllStops = false;
let isSelectingCatcherStop = false;
let catcherStopMinDistanceKm = 3;
let latestPowerupStatus = null;
let tokenSecondsRemaining = null;
let isFirstMapLoad = true;
const seenAlarmIds = new Set();

// --- TIMER ---
const timer = createGameTimer({
    elementId: 'top-timer',
    serverNowIso: cfg.nowTime,
    startIso: cfg.startTime,
    endIso: cfg.endTime,
    midIso: cfg.midTime,
    enableSwap: cfg.enableSwap,
    roleHint: currentRole,
    onTick: () => {
        if (cachedVisibleLocations.length > 0) {
            renderTeamLocations(cachedVisibleLocations);
        }
        if (currentPhase === 'game' && tokenSecondsRemaining !== null) {
            tokenSecondsRemaining = Math.max(0, tokenSecondsRemaining - 1);
            updateTokenPill();
            if (tokenSecondsRemaining === 0) {
                pollTeamSync();
            }
        }
    },
});

// --- DRAWER & 4-TAB NAVIGATION ---
const drawer = document.getElementById('team-drawer');
const drawerHandle = document.getElementById('drawer-handle');
const drawerHandleLabel = document.getElementById('drawer-handle-label');

function setDrawerOpen(open) {
    if (!drawer) return;
    drawer.classList.toggle('is-open', open);
    if (drawerHandleLabel) {
        drawerHandleLabel.textContent = open ? 'Menü zuklappen ▾' : 'Menü & Aktionen öffnen ▴';
    }
    setTimeout(() => map.invalidateSize(), 280);
}

drawerHandle?.addEventListener('click', () => {
    setDrawerOpen(!drawer.classList.contains('is-open'));
});

document.querySelectorAll('.team-drawer-tab').forEach(btn => {
    btn.addEventListener('click', () => {
        const tabId = btn.dataset.tab;
        document.querySelectorAll('.team-drawer-tab').forEach(b => b.classList.toggle('is-active', b === btn));
        document.querySelectorAll('.drawer-tab-panel').forEach(p => {
            p.classList.toggle('is-active', p.id === `tab-${tabId}`);
        });
        if (!drawer.classList.contains('is-open')) setDrawerOpen(true);
    });
});

// --- LEAFLET MAP SETUP ---
const map = L.map('team-map', { zoomControl: false }).setView([52.2649, 10.5264], 12);
L.control.zoom({ position: 'topright' }).addTo(map);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap',
}).addTo(map);

const stopMarkers = {};
const inactiveStopsLayer = L.layerGroup().addTo(map);
const inactiveStopMarkers = {};
const teamLocationsLayer = L.layerGroup().addTo(map);
const teamMarkers = {};
const teamAccuracyCircles = {};
const geofenceLayer = L.layerGroup().addTo(map);
const telemetryLayer = L.layerGroup().addTo(map);
const radarLayer = L.layerGroup().addTo(map);
let adminMarker = null;
let catcherExclusionCircle = null;
let flatTireStationMarker = null;

// Locate Control
const LocateControl = L.Control.extend({
    options: { position: 'topright' },
    onAdd() {
        const box = L.DomUtil.create('div', 'leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', '', box);
        btn.href = '#';
        btn.title = 'Eigenen Standort zentrieren';
        btn.textContent = '📍';
        btn.style.cssText = 'font-size:17px;width:30px;height:30px;line-height:30px;text-align:center;background:#fff;color:#111;display:block;text-decoration:none;';
        L.DomEvent.disableClickPropagation(box);
        L.DomEvent.on(btn, 'click', e => {
            L.DomEvent.preventDefault(e);
            const me = cachedVisibleLocations.find(l => l.is_self || l.id === teamId);
            if (me) map.flyTo([me.lat, me.lon], Math.max(map.getZoom(), 16));
            else showToast('Euer GPS-Standort liegt noch nicht vor. Bitte Traccar prüfen.', 'warn');
        });
        return box;
    },
});
map.addControl(new LocateControl());

// Alle-Haltestellen-Toggle für Läufer
if (currentRole === 'läufer' && ['pre_game', 'game', 'post_game'].includes(currentPhase)) {
    const AllStopsCtrl = L.Control.extend({
        options: { position: 'topleft' },
        onAdd() {
            const box = L.DomUtil.create('div', 'leaflet-bar');
            box.style.cssText = 'background:#fff;border:2px solid #049EAB;padding:5px 9px;font-size:12px;';
            box.innerHTML = `<label style="margin:0;display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" style="margin:0;width:15px;height:15px;"><span style="font-weight:900;color:#049EAB;">ALLE HALTESTELLEN</span></label>`;
            L.DomEvent.disableClickPropagation(box);
            box.querySelector('input').addEventListener('change', e => {
                showAllStops = e.target.checked;
                renderInactiveStops();
            });
            return box;
        },
    });
    map.addControl(new AllStopsCtrl());
}

// Nextbike Control
if (cfg.nextbikeEnabled && currentPhase !== 'finished') {
    attachNextbikeControl({
        map,
        queryString: `slug=${encodeURIComponent(teamSlug)}`,
        storageKey: 'catchme_nextbike_layer',
    });
}

// --- MAP RENDERER ---
function renderGeofences(outer, exclusion) {
    geofenceLayer.clearLayers();
    if (Array.isArray(outer) && outer.length >= 3) {
        L.polygon(outer, { color: '#EB6502', weight: 3, fill: false })
            .bindTooltip('Spielfeldbegrenzung', { sticky: true })
            .addTo(geofenceLayer);
    }
    if (Array.isArray(exclusion)) {
        exclusion.forEach(zone => {
            if (Array.isArray(zone) && zone.length >= 3) {
                L.polygon(zone, { color: '#C81E1E', weight: 2, fillColor: 'url(#red-hatch)', fillOpacity: 1 })
                    .bindTooltip('Sperrzone', { sticky: true })
                    .addTo(geofenceLayer);
            }
        });
    }
}

async function renderInactiveStops() {
    if (!showAllStops || currentRole !== 'läufer' || !['pre_game', 'game', 'post_game'].includes(currentPhase)) {
        inactiveStopsLayer.clearLayers();
        Object.keys(inactiveStopMarkers).forEach(k => delete inactiveStopMarkers[k]);
        return;
    }
    if (!allStopsCache) {
        const { ok, data } = await apiFetchJson(`/api/all_stops?slug=${encodeURIComponent(teamSlug)}`);
        if (!ok || !Array.isArray(data)) return;
        allStopsCache = data;
    }
    const visible = new Set();
    allStopsCache.forEach(stop => {
        if (lastActiveStopNames.has(stop.name)) return;
        visible.add(stop.name);
        if (!inactiveStopMarkers[stop.name]) {
            const color = stop.factor > 1 ? '#EB6502' : (stop.factor < 1 ? '#30667D' : '#4E8293');
            const m = L.circleMarker([stop.lat, stop.lon], {
                radius: 5, fillOpacity: 0.45, color, fillColor: color, weight: 1,
            }).bindPopup(`<div style="text-align:center;"><b style="color:#049EAB;">${escapeHtml(stop.name)}</b><br><i>(Aktuell nicht aktiv · ${formatStopPoints(stop.factor, baseStopPoints)})</i></div>`);
            m.addTo(inactiveStopsLayer);
            inactiveStopMarkers[stop.name] = m;
        }
    });
    Object.keys(inactiveStopMarkers).forEach(name => {
        if (!visible.has(name)) {
            inactiveStopsLayer.removeLayer(inactiveStopMarkers[name]);
            delete inactiveStopMarkers[name];
        }
    });
}

function renderRunnerStops(activeStops, bonusList) {
    const bonusSet = new Set(bonusList || []);
    const select = document.getElementById('stop-select');
    const prevVal = select ? select.value : '';
    let optsHtml = '<option value="">-- Haltestelle auswählen --</option>';
    const activeNames = new Set();
    const bounds = [];

    (activeStops || []).forEach(stop => {
        activeNames.add(stop.name);
        bounds.push([stop.lat, stop.lon]);
        const isBonus = bonusSet.has(stop.name);
        const blk = cachedBlockedStops[stop.name];
        const isBlocked = Boolean(blk);
        optsHtml += `<option value="${escapeHtml(stop.name)}">${escapeHtml(stop.name)}${isBonus ? ' (Bonus)' : ''}${isBlocked ? ' (Baustelle)' : ''}</option>`;

        let actionHtml = '';
        if (isBlocked) {
            actionHtml = `<div style="color:#C81E1E;font-weight:700;margin-top:6px;">🚧 Baustelle (noch ${formatCountdownSec(blk.remaining_sec)} Min.)</div>`;
        } else if (currentPhase === 'pre_game') {
            actionHtml = `<button type="button" class="btn btn-sm btn-neutral" disabled style="margin-top:6px;">Ab Spielstart eintragbar</button>`;
        } else {
            actionHtml = `<button type="button" class="btn btn-sm btn-green" style="margin-top:6px;" data-claim-stop="${escapeHtml(stop.name)}">Haltestelle melden</button>`;
        }

        const factorLine = stop.factor !== 1
            ? `<div style="font-size:0.86em;font-weight:700;color:${stop.factor > 1 ? '#EB6502' : '#4E8293'};">${stop.factor > 1 ? '⭐' : '⚠️'} Wertigkeit: ${formatStopPoints(stop.factor, baseStopPoints)}</div>`
            : '';
        const bonusLine = isBonus
            ? `<div style="font-size:0.86em;font-weight:700;color:#e11d48;">🎁 Bonushaltestelle (+Extrapunkte!)</div>`
            : '';

        const popupHtml = `<div style="text-align:center;min-width:150px;"><b style="color:#049EAB;font-size:1.05em;">${escapeHtml(stop.name)}</b>${factorLine}${bonusLine}${actionHtml}</div>`;

        let icon = new L.Icon.Default();
        if (isBlocked) {
            icon = L.divIcon({
                className: 'custom-construction-icon',
                html: '<div class="map-pin-round" style="background:#C81E1E;width:28px;height:28px;border:3px solid #FEF08A;display:flex;align-items:center;justify-content:center;font-size:14px;">🚧</div>',
                iconSize: [34, 34], iconAnchor: [17, 17],
            });
        } else if (isBonus) {
            icon = L.divIcon({
                className: 'custom-bonus-stop-icon',
                html: '<div class="map-pin-round" style="background:#e11d48;width:28px;height:28px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;font-size:14px;animation:pulse-bonus 1.5s infinite;">🎁</div>',
                iconSize: [34, 34], iconAnchor: [17, 17],
            });
        } else if (stop.factor > 1) {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#EB6502;width:24px;height:24px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:12px;">⭐</div>',
                iconSize: [30, 30], iconAnchor: [15, 15],
            });
        } else if (stop.factor < 1) {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#4E8293;width:24px;height:24px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;">⚠️</div>',
                iconSize: [30, 30], iconAnchor: [15, 15],
            });
        }

        if (stopMarkers[stop.name]) {
            stopMarkers[stop.name].setLatLng([stop.lat, stop.lon]).setIcon(icon).setPopupContent(popupHtml);
        } else {
            stopMarkers[stop.name] = L.marker([stop.lat, stop.lon], { icon }).bindPopup(popupHtml).addTo(map);
        }
    });

    Object.keys(stopMarkers).forEach(name => {
        if (!activeNames.has(name)) {
            map.removeLayer(stopMarkers[name]);
            delete stopMarkers[name];
        }
    });
    lastActiveStopNames = activeNames;
    renderInactiveStops();

    if (select && document.activeElement !== select) {
        select.innerHTML = optsHtml;
        select.value = prevVal;
    }
    if (bounds.length > 0 && isFirstMapLoad) {
        map.fitBounds(bounds, { padding: [40, 40] });
        isFirstMapLoad = false;
    }
}

async function renderCatcherAllStops() {
    if (currentRole === 'läufer' || currentPhase === 'finished') return;
    if (!allStopsCache) {
        const { ok, data } = await apiFetchJson(`/api/all_stops?slug=${encodeURIComponent(teamSlug)}`);
        if (!ok || !Array.isArray(data)) return;
        allStopsCache = data;
    }
    const myLoc = cachedVisibleLocations.find(l => l.is_self || l.id === teamId);
    const bounds = [];

    allStopsCache.forEach(stop => {
        bounds.push([stop.lat, stop.lon]);
        const isMission = cachedActiveCatcherMission && cachedActiveCatcherMission.target_stop === stop.name;
        const factorLine = stop.factor !== 1
            ? `<div style="font-size:0.85em;color:${stop.factor > 1 ? '#EB6502' : '#4E8293'};font-weight:700;">Wertigkeit: ${formatStopPoints(stop.factor, baseStopPoints)}</div>`
            : '';

        let missionHtml = '';
        if (isMission) {
            missionHtml = `<button type="button" class="btn btn-sm btn-green" style="margin-top:6px;" data-claim-stop="${escapeHtml(stop.name)}">📍 Mission einreichen</button>`;
        } else if (isSelectingCatcherStop && currentPhase === 'game') {
            if (myLoc) {
                const distKm = haversineMeters(myLoc.lat, myLoc.lon, stop.lat, stop.lon) / 1000.0;
                if (distKm >= catcherStopMinDistanceKm) {
                    const cost = latestPowerupStatus?.catalog?.catcher_stop?.cost ?? 18;
                    missionHtml = `<div style="color:#2F7D32;font-weight:700;font-size:0.85em;margin-top:4px;">Entfernung: ${distKm.toFixed(2)} km</div><button type="button" class="btn btn-sm btn-orange" style="margin-top:4px;" data-buy-catcher-stop="${escapeHtml(stop.name)}">Als Mission wählen (${cost} Tokens)</button>`;
                } else {
                    missionHtml = `<div style="color:#C81E1E;font-weight:700;font-size:0.84em;margin-top:4px;">Zu nah (${distKm.toFixed(2)} km &lt; ${catcherStopMinDistanceKm} km)</div>`;
                }
            } else {
                missionHtml = `<div style="color:#C81E1E;font-size:0.84em;margin-top:4px;">Eigener GPS-Standort fehlt</div>`;
            }
        }

        const popupHtml = `<div style="text-align:center;"><b style="color:#049EAB;">${escapeHtml(stop.name)}</b>${factorLine}${missionHtml}</div>`;
        let icon;
        if (isMission) {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#2F7D32;width:28px;height:28px;border:3px solid #fff;display:flex;align-items:center;justify-content:center;font-size:14px;">🎯</div>',
                iconSize: [34, 34], iconAnchor: [17, 17],
            });
        } else if (stop.factor > 1) {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#EB6502;width:22px;height:22px;border:2px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;">⭐</div>',
                iconSize: [26, 26], iconAnchor: [13, 13],
            });
        } else if (stop.factor < 1) {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#4E8293;width:22px;height:22px;border:2px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;">⚠️</div>',
                iconSize: [26, 26], iconAnchor: [13, 13],
            });
        } else {
            icon = L.divIcon({
                className: 'custom-factor-icon',
                html: '<div class="map-pin-round" style="background:#049EAB;width:13px;height:13px;border:2px solid #fff;box-shadow:0 1px 3px rgba(0,0,0,0.4);"></div>',
                iconSize: [17, 17], iconAnchor: [8, 8],
            });
        }

        if (stopMarkers[stop.name]) {
            stopMarkers[stop.name].setLatLng([stop.lat, stop.lon]).setIcon(icon).setPopupContent(popupHtml);
        } else {
            stopMarkers[stop.name] = L.marker([stop.lat, stop.lon], { icon }).bindPopup(popupHtml).addTo(map);
        }
    });

    if (bounds.length > 0 && isFirstMapLoad) {
        map.fitBounds(bounds, { padding: [40, 40] });
        isFirstMapLoad = false;
    }
}

function renderTeamLocations(locations) {
    if (currentPhase === 'finished') {
        teamLocationsLayer.clearLayers();
        return;
    }
    const nowMs = timer.getNowMs();
    const seen = new Set();

    (locations || []).forEach(loc => {
        const key = String(loc.id);
        seen.add(key);
        const isSelf = Boolean(loc.is_self || loc.id === teamId);
        const bg = loc.role === 'fänger' ? '#EB6502' : (loc.role === 'läufer' ? '#AEC905' : '#4E8293');
        const size = isSelf ? 22 : 18;
        const border = isSelf ? '4px solid #049EAB' : '3px solid #1F2933';
        const timeAgo = formatTimeAgo(loc.updated_at, nowMs);
        const diffSec = Math.max(0, Math.floor((nowMs - loc.updated_at * 1000) / 1000));

        const icon = L.divIcon({
            className: 'custom-team-icon',
            html: `<div class="map-pin-round" style="background:${bg};width:${size}px;height:${size}px;border:${border};box-shadow:0 0 8px rgba(0,0,0,0.6);"></div>`,
            iconSize: [size + 8, size + 8],
            iconAnchor: [(size + 8) / 2, (size + 8) / 2],
        });

        let teleHtml = '';
        const scan = cachedTelemetryScans[loc.id];
        if (scan) {
            teleHtml = `<div style="margin-top:6px;padding:4px 6px;background:#FDF0E6;border:1px solid #EB6502;font-size:0.82em;"><b>📡 Telemetrie</b><br>${scan.speed_kmh ?? 'k. A.'} km/h · ${scan.course ?? 'k. A.'}°</div>`;
        }
        let catchBtn = '';
        if (currentRole === 'fänger' && loc.role === 'läufer' && !isSelf && ['game', 'post_game'].includes(currentPhase)) {
            catchBtn = `<button type="button" class="btn btn-sm btn-green" style="margin-top:8px;width:100%;" data-catch-prey="${escapeHtml(loc.id)}">Fang melden</button>`;
        }

        const popup = `
            <div style="text-align:center;min-width:150px;">
                <b>${isSelf ? '📍 Euer Standort (' + escapeHtml(loc.name) + ')' : escapeHtml(loc.name)}</b><br>
                <span class="badge role-${escapeHtml(loc.role)}" style="margin:4px 0;">${escapeHtml(loc.role)}</span>
                <div style="font-size:0.82em;color:#52606D;border-top:1px solid #E2E8F0;padding-top:4px;margin-top:4px;">
                    GPS-Signal: <b style="color:${diffSec > 120 ? '#C81E1E' : '#2F7D32'};">${timeAgo}</b>
                </div>
                ${teleHtml}${catchBtn}
            </div>
        `;

        if (loc.accuracy && Number(loc.accuracy) > 0) {
            if (teamAccuracyCircles[key]) {
                teamAccuracyCircles[key].setLatLng([loc.lat, loc.lon]).setRadius(Number(loc.accuracy));
            } else {
                teamAccuracyCircles[key] = L.circle([loc.lat, loc.lon], {
                    radius: Number(loc.accuracy), color: bg, fillColor: bg, fillOpacity: 0.14, weight: 1, interactive: false,
                }).addTo(teamLocationsLayer);
            }
        } else if (teamAccuracyCircles[key]) {
            teamLocationsLayer.removeLayer(teamAccuracyCircles[key]);
            delete teamAccuracyCircles[key];
        }

        if (teamMarkers[key]) {
            teamMarkers[key].setLatLng([loc.lat, loc.lon]).setIcon(icon).setPopupContent(popup);
        } else {
            teamMarkers[key] = L.marker([loc.lat, loc.lon], { icon, zIndexOffset: isSelf ? 2000 : 1500 })
                .bindPopup(popup)
                .addTo(teamLocationsLayer);
        }
    });

    Object.keys(teamMarkers).forEach(k => {
        if (!seen.has(k)) {
            teamLocationsLayer.removeLayer(teamMarkers[k]);
            delete teamMarkers[k];
            if (teamAccuracyCircles[k]) {
                teamLocationsLayer.removeLayer(teamAccuracyCircles[k]);
                delete teamAccuracyCircles[k];
            }
        }
    });
}

function renderPowerupOverlays(locState, powerups) {
    // Admin location
    const adm = locState.admin_location;
    if (adm && currentPhase !== 'finished') {
        const icon = L.divIcon({
            className: 'custom-admin-icon',
            html: '<div class="map-pin-round" style="background:#f59e0b;width:28px;height:28px;border:3px solid #78350f;display:flex;align-items:center;justify-content:center;font-size:14px;">👑</div>',
            iconSize: [34, 34], iconAnchor: [17, 17],
        });
        const popup = `<div style="text-align:center;"><b>👑 Admin (Live)</b><br><span style="font-size:0.82em;">Stand: ${formatClock(adm.updated_at * 1000)}</span></div>`;
        if (adminMarker) adminMarker.setLatLng([adm.lat, adm.lon]).setPopupContent(popup);
        else adminMarker = L.marker([adm.lat, adm.lon], { icon, zIndexOffset: 2200 }).bindPopup(popup).addTo(map);
    } else if (adminMarker) {
        map.removeLayer(adminMarker);
        adminMarker = null;
    }

    // Telemetry routes
    telemetryLayer.clearLayers();
    Object.values(cachedTelemetryScans || {}).forEach(sc => {
        if (sc && Array.isArray(sc.route) && sc.route.length >= 2) {
            L.polyline(sc.route.map(pt => [pt.lat, pt.lon]), {
                color: '#7c3aed', weight: 4, opacity: 0.78, dashArray: '6, 6',
            }).bindTooltip(`📡 Route ${escapeHtml(sc.team_name)}`).addTo(telemetryLayer);
        }
    });

    // Radar stops
    const activeOwn = powerups?.active_own_powerups || locState.active_own_powerups || [];
    cachedActiveCatcherMission = activeOwn.find(p => p.powerup_type === 'catcher_stop') || null;
    cachedRadarStops = powerups?.radar_stops || [];

    radarLayer.clearLayers();
    cachedRadarStops.forEach(s => {
        const icon = L.divIcon({
            className: 'custom-radar-icon',
            html: `<div class="map-pin-round" style="background:${s.is_bonus ? '#e11d48' : '#0284c7'};width:26px;height:26px;border:3px solid #FEF08A;display:flex;align-items:center;justify-content:center;color:#fff;font-size:13px;">${s.is_bonus ? '🎁' : '📡'}</div>`,
            iconSize: [32, 32], iconAnchor: [16, 16],
        });
        L.marker([s.lat, s.lon], { icon, zIndexOffset: 1800 })
            .bindPopup(`<div style="text-align:center;"><b style="color:#0284c7;">📡 Radar: ${escapeHtml(s.name)}</b><br>Aktive Läufer-Haltestelle${s.is_bonus ? ' (🎁 Bonus!)' : ''}</div>`)
            .addTo(radarLayer);
    });

    // Catcher-stop selection exclusion circle
    if (isSelectingCatcherStop) {
        const me = cachedVisibleLocations.find(l => l.is_self || l.id === teamId);
        if (me) {
            const radM = catcherStopMinDistanceKm * 1000;
            if (catcherExclusionCircle) catcherExclusionCircle.setLatLng([me.lat, me.lon]).setRadius(radM);
            else {
                catcherExclusionCircle = L.circle([me.lat, me.lon], {
                    radius: radM, color: '#C81E1E', fillColor: '#C81E1E', fillOpacity: 0.12, weight: 2, dashArray: '6,4', interactive: false,
                }).addTo(map);
            }
        }
    } else if (catcherExclusionCircle) {
        map.removeLayer(catcherExclusionCircle);
        catcherExclusionCircle = null;
    }
}

function renderAlerts(locState) {
    const gpsEl = document.getElementById('gps-warning-banner');
    if (gpsEl) {
        if (locState.gps_warning) {
            const m = locState.missing_minutes || 2;
            gpsEl.style.display = 'block';
            gpsEl.style.background = m >= 5 ? '#C81E1E' : '#EB6502';
            gpsEl.style.color = '#FFFFFF';
            gpsEl.innerHTML = m >= 5
                ? `⚠️ ACHTUNG: Seit über ${m} Min. kein GPS-Standort! Bitte Traccar-App prüfen und manuellen Standort senden.`
                : `⚠️ HINWEIS: Seit über ${m} Min. kein GPS-Update erhalten. Falls ihr unterwegs seid, prüft Traccar.`;
        } else {
            gpsEl.style.display = 'none';
        }
    }

    const gfEl = document.getElementById('geofence-warning-banner');
    if (gfEl) {
        gfEl.style.display = locState.geofence_violation_active ? 'block' : 'none';
    }

    const alarmBox = document.getElementById('powerup-alarm-container');
    if (!alarmBox) return;
    const alarms = locState.active_alarms || [];
    if (alarms.length === 0 || currentPhase === 'finished') {
        alarmBox.innerHTML = '';
        if (flatTireStationMarker) { map.removeLayer(flatTireStationMarker); flatTireStationMarker = null; }
        return;
    }

    let html = '';
    let activeFlatStation = null;
    let vibrate = false;

    alarms.forEach(al => {
        if (!seenAlarmIds.has(al.id) && (al.powerup_type === 'force_exit' || (al.powerup_type === 'nextbike_flat_tire' && !al.acknowledged))) {
            seenAlarmIds.add(al.id);
            vibrate = true;
        }
        if (al.powerup_type === 'force_exit') {
            html += `
                <div class="team-alert-banner" style="background:#C81E1E;color:#fff;">
                    <div>🚨 <b>ZWANGSAUSSTIEG!</b> Steigt an der nächsten Haltestelle sofort aus!</div>
                    ${al.payload?.show_30min_rule_hint ? '<div style="font-size:0.84em;font-weight:400;margin-top:3px;">Ausnahme: Bei 30-Min.-Takt weiter bis zum nächsten Knotenpunkt.</div>' : ''}
                    <button type="button" class="btn btn-sm btn-green" style="margin-top:8px;" data-ack-id="${escapeHtml(al.id)}" data-ack-resp="acknowledged">Verstanden / Ausgestiegen</button>
                </div>
            `;
        } else if (al.powerup_type === 'nextbike_flat_tire') {
            const st = al.payload?.station || {};
            if (al.runner_response === 'bike_yes') {
                activeFlatStation = st;
                html += `<div class="team-alert-banner" style="background:#0052A5;color:#fff;">🚲 <b>PLATTFUSS AKTIV:</b> Stellt euer Nextbike an <b>${escapeHtml(st.name || 'Station')}</b> ab (noch ${formatCountdownSec(al.remaining_sec)} Min.). Danach 5 Min. Sperre!</div>`;
            } else {
                html += `
                    <div class="team-alert-banner" style="background:#0052A5;color:#fff;">
                        <div>🚲 <b>PLATTFUSS-ALARM!</b> Fahrt ihr Nextbike? Dann sofort abstellen an <b>${escapeHtml(st.name || 'Station')}</b> (${st.distance_m || '?'} m)!</div>
                        <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap;margin-top:8px;">
                            <button type="button" class="btn btn-sm btn-green" data-ack-id="${escapeHtml(al.id)}" data-ack-resp="bike_yes">Ja, fahren zur Station</button>
                            <button type="button" class="btn btn-sm btn-outline" data-ack-id="${escapeHtml(al.id)}" data-ack-resp="bike_no">Nein, kein Fahrrad</button>
                        </div>
                    </div>
                `;
            }
        } else if (al.powerup_type === 'bounty') {
            const extra = al.payload?.extra_points || 3;
            html += `<div class="team-alert-banner" style="background:#5B21B6;color:#fff;">🎯 <b>KOPFGELD AUF EUCH!</b> ${al.is_counting ? `Aktiv bis ${formatClock(al.expires_at)}` : `Startet um ${formatClock(al.active_from)}`} (+${extra} Pkt. für Fänger)</div>`;
        }
    });

    alarmBox.innerHTML = html;
    if (vibrate && navigator.vibrate) {
        try { navigator.vibrate([250, 100, 250]); } catch {}
    }

    if (activeFlatStation?.lat && activeFlatStation?.lon) {
        const icon = L.divIcon({
            className: 'nextbike-station-icon',
            html: '<div class="map-pin-round" style="background:#0052A5;color:#fff;border:3px solid #E7D425;width:30px;height:30px;display:flex;align-items:center;justify-content:center;font-size:15px;">🚲</div>',
            iconSize: [36, 36], iconAnchor: [18, 18],
        });
        const popup = `<div style="text-align:center;"><b>🚲 Zwangsrückgabe</b><br>${escapeHtml(activeFlatStation.name)}</div>`;
        if (flatTireStationMarker) flatTireStationMarker.setLatLng([activeFlatStation.lat, activeFlatStation.lon]).setPopupContent(popup);
        else flatTireStationMarker = L.marker([activeFlatStation.lat, activeFlatStation.lon], { icon, zIndexOffset: 2300 }).bindPopup(popup).addTo(map);
    } else if (flatTireStationMarker) {
        map.removeLayer(flatTireStationMarker);
        flatTireStationMarker = null;
    }
}

// --- LEADERBOARD, LOG & ANFRAGEN ---
function renderLeaderboard(board) {
    const tbody = document.getElementById('team-leaderboard-tbody');
    if (!tbody) return;
    tbody.innerHTML = (board || []).map((entry, idx) => {
        let cls = '';
        if (entry.id === teamId) cls = currentRole === 'läufer' ? 'is-self-runner' : (currentRole === 'fänger' ? 'is-self-catcher' : '');
        return `<tr class="${cls}"><td><b>#${idx + 1}</b></td><td>${escapeHtml(entry.display_name)} <span class="badge role-${escapeHtml(entry.role)}">${escapeHtml(entry.role)}</span></td><td style="font-weight:900;color:var(--vcd-petrol-dark);">${entry.score}</td></tr>`;
    }).join('');
}

function renderTeamLog(logs) {
    const box = document.getElementById('team-log-list');
    if (!box) return;
    const filtered = (logs || []).filter(e => e.team === teamId || e.hunter === teamId || e.prey === teamId || e.type === 'system');
    if (filtered.length === 0) {
        box.innerHTML = '<div class="ticker-row" style="color:var(--vcd-ink-muted);">Noch keine Aktionen verzeichnet.</div>';
        return;
    }
    box.innerHTML = filtered.map(e => {
        const ts = formatClock(e.actual_timestamp || e.timestamp);
        const col = e.actual_timestamp ? 'var(--vcd-success)' : 'var(--vcd-petrol-dark)';
        return `<div class="ticker-row"><span class="ticker-ts" style="color:${col};">[${escapeHtml(ts)}]</span>${escapeHtml(e.desc)}${e.is_late ? ' <span class="badge badge-catcher">Nachtrag</span>' : ''}</div>`;
    }).join('');
}

function renderPendingBoxes(myPending, oppCatches) {
    const oppBox = document.getElementById('opponent-pending-catches');
    if (oppBox) {
        if (!oppCatches || oppCatches.length === 0) {
            oppBox.style.display = 'none';
            oppBox.innerHTML = '';
        } else {
            oppBox.style.display = 'block';
            oppBox.innerHTML = `<h4 style="color:var(--vcd-orange);margin-bottom:8px;">Ausstehende Fang-Bestätigung</h4>` + oppCatches.map(r => `
                <div class="vcd-callout vcd-callout--orange">
                    <div style="margin-bottom:8px;"><b>${escapeHtml(r.hunter_name || 'Fänger')}</b> meldet: <b>${escapeHtml(r.prey_name || 'Läufer')}</b> wurde gefangen. Stimmt das?</div>
                    <button type="button" class="btn btn-sm btn-green" data-confirm-catch-hunter="${escapeHtml(r.hunter)}" data-confirm-catch-prey="${escapeHtml(r.prey)}">Bestätigen</button>
                </div>
            `).join('');
        }
    }

    const myBox = document.getElementById('my-pending-requests');
    if (myBox) {
        if (!myPending || myPending.length === 0) {
            myBox.style.display = 'none';
            myBox.innerHTML = '';
        } else {
            myBox.style.display = 'block';
            myBox.innerHTML = `<h4 style="margin-bottom:8px;">Eure offenen Anfragen (${myPending.length})</h4>` + myPending.map(r => {
                const desc = r.type === 'stop'
                    ? `Haltestelle: <b>${escapeHtml(r.stop)}</b>`
                    : `Fang: <b>${escapeHtml(r.hunter_name)}</b> → <b>${escapeHtml(r.prey_name)}</b>`;
                return `
                    <div class="vcd-callout" style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
                        <div>${desc}<div style="font-size:0.78em;color:var(--vcd-ink-muted);">${formatClock(r.timestamp)}</div></div>
                        <button type="button" class="btn btn-sm btn-danger" data-undo-req="${escapeHtml(r.id)}">Zurückziehen</button>
                    </div>
                `;
            }).join('');
        }
    }
}

// --- POWERUP SHOP (FÄNGER) ---
function updateTokenPill() {
    const pill = document.getElementById('token-balance-pill');
    const tabBadge = document.getElementById('shop-tab-tokens');
    if (!latestPowerupStatus?.tokens) return;
    const bal = latestPowerupStatus.tokens.balance || 0;
    if (tabBadge) tabBadge.textContent = `(${bal})`;
    if (pill) {
        pill.textContent = currentPhase === 'game' && tokenSecondsRemaining !== null
            ? `🪙 ${bal} Tokens · +1 in ${formatCountdownSec(tokenSecondsRemaining)}`
            : `🪙 ${bal} Tokens`;
    }
}

function renderPowerupShop(data) {
    latestPowerupStatus = data;
    if (data?.tokens) {
        tokenSecondsRemaining = data.tokens.next_token_in_sec;
        updateTokenPill();
    }
    if (currentRole !== 'fänger') return;

    const activePanel = document.getElementById('active-powerups-panel');
    const catalogEl = document.getElementById('powerup-shop-catalog');
    if (!activePanel || !catalogEl) return;

    let actHtml = '';
    (data.active_own_powerups || []).forEach(p => {
        const info = data.catalog?.[p.powerup_type] || {};
        const rem = p.remaining_sec !== null ? ` · noch ${formatCountdownSec(p.remaining_sec)}` : '';
        let extra = '';
        if (p.powerup_type === 'catcher_stop') {
            extra = `<div style="margin-top:6px;">Ziel: <b>${escapeHtml(p.target_stop)}</b> <button type="button" class="btn btn-sm btn-green" style="margin-left:6px;" data-claim-stop="${escapeHtml(p.target_stop)}">Mission einreichen</button></div>`;
        } else if (p.powerup_type === 'catch_admin') {
            extra = p.pending_admin_catch
                ? `<div style="margin-top:6px;color:var(--vcd-orange);font-weight:700;">⏳ Admin-Fang-Meldung wartet auf Bestätigung...</div>`
                : `<div style="margin-top:6px;"><button type="button" class="btn btn-sm btn-orange" id="btn-report-admin-catch">👑 Admin gefangen melden</button></div>`;
        } else if (p.powerup_type === 'nextbike_flat_tire' && p.payload?.runner_response === 'bike_yes') {
            extra = `<div style="margin-top:4px;color:var(--vcd-success);font-weight:700;">🎯 Treffer! Ziel muss zu Station ${escapeHtml(p.payload.station?.name || '')}</div>`;
        }
        actHtml += `<div class="vcd-callout vcd-callout--green"><b>⚡ Aktiv: ${escapeHtml(info.name || p.powerup_type)}</b>${rem}${p.target_team_name ? ` → ${escapeHtml(p.target_team_name)}` : ''}${extra}</div>`;
    });
    (data.recent_feedback || []).forEach(fb => {
        if (fb.runner_response === 'bike_yes') {
            actHtml += `<div class="vcd-callout vcd-callout--green">🎯 <b>Treffer:</b> ${escapeHtml(fb.target_team_name)} muss zu <b>${escapeHtml(fb.station?.name || '')}</b>.</div>`;
        } else if (fb.runner_response === 'bike_no') {
            actHtml += `<div class="vcd-callout">🚶 ${escapeHtml(fb.target_team_name)} fährt aktuell kein Nextbike.</div>`;
        }
    });
    activePanel.innerHTML = actHtml;

    if (!data.shop_enabled) {
        catalogEl.innerHTML = '<div class="vcd-callout">Der Powerup-Shop ist deaktiviert.</div>';
        return;
    }

    // Re-Render pausieren, wenn ein Formularfeld im Shop fokussiert ist
    if (document.activeElement && catalogEl.contains(document.activeElement) && ['SELECT', 'INPUT'].includes(document.activeElement.tagName)) {
        return;
    }

    const openKeys = new Set();
    catalogEl.querySelectorAll('details.powerup-card[open]').forEach(d => openKeys.add(d.dataset.key));
    const savedVals = {};
    catalogEl.querySelectorAll('select[id], input[id]').forEach(el => { savedVals[el.id] = el.value; });

    const runners = data.runner_teams || [];
    const radarStops = data.radar_stops || [];
    const bal = data.tokens?.balance || 0;
    const order = [
        'reveal_stops', 'catcher_stop', 'force_exit', 'nextbike_flat_tire',
        'telemetry_scan', 'catcher_alliance', 'bonus_sabotage', 'stop_veto',
        'stop_construction', 'bounty', 'catch_admin',
    ];

    catalogEl.innerHTML = order.map(pKey => {
        const item = data.catalog?.[pKey];
        if (!item || !item.visible) return '';

        const limitReached = item.limit > 0 && item.used_count >= item.limit;
        const isCd = item.cooldown_remaining_sec > 0;
        const locked = currentPhase !== 'game' || item.endgame_locked || !item.prereq_ok || limitReached || isCd;
        const cannotAfford = bal < (item.min_cost || item.cost || 0);

        let reason = '';
        if (currentPhase !== 'game') reason = 'Nur im aktiven Spiel';
        else if (item.endgame_locked) reason = `Endspiel-Sperre (${item.endgame_lock_min} Min.)`;
        else if (!item.prereq_ok) reason = item.prereq_reason;
        else if (limitReached) reason = `Limit erreicht (${item.used_count}/${item.limit})`;
        else if (isCd) reason = `Cooldown: ${formatCountdownSec(item.cooldown_remaining_sec)}`;

        let controls = '';
        if (['force_exit', 'nextbike_flat_tire', 'telemetry_scan', 'stop_veto', 'bounty'].includes(pKey)) {
            controls = `<select id="pu-target-${pKey}" style="margin-top:8px;"><option value="">-- Läufer-Team wählen --</option>` +
                runners.map(r => {
                    const tCd = item.target_cooldowns?.[r.id];
                    return `<option value="${escapeHtml(r.id)}" ${tCd ? 'disabled' : ''}>${escapeHtml(r.name)}${tCd ? ` (Cooldown ${formatCountdownSec(tCd)})` : ''}</option>`;
                }).join('') + `</select>`;
        } else if (pKey === 'stop_construction') {
            controls = radarStops.length === 0
                ? '<div class="form-help" style="color:var(--vcd-orange);font-weight:700;">Zuerst „Haltestellen-Radar“ aktivieren, um aktive Haltestellen zu sehen.</div>'
                : `<select id="pu-stop-${pKey}" style="margin-top:8px;"><option value="">-- Radar-Haltestelle wählen --</option>` +
                    radarStops.map(s => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.name)}</option>`).join('') + `</select>`;
        } else if (pKey === 'catch_admin') {
            const minC = item.min_cost || 5;
            const maxC = item.max_cost || 60;
            const defC = Math.min(Math.max(minC, item.cost || 20), Math.max(minC, bal));
            controls = `<div class="form-group" style="margin:8px 0 0;"><label class="form-label" style="font-size:0.8rem;">Token-Einsatz (1 Token = 1 Min., ${minC}–${maxC}):</label><input type="number" id="pu-cost-catch_admin" min="${minC}" max="${maxC}" value="${defC}"></div>`;
        }

        const costLabel = pKey === 'catch_admin' ? `ab ${item.min_cost || 5} T` : `${item.cost} T`;
        const extraDisabled = pKey === 'stop_construction' && radarStops.length === 0;
        const actionBtn = pKey === 'catcher_stop'
            ? `<button type="button" class="btn btn-sm btn-orange btn-block" style="margin-top:10px;" ${(locked || cannotAfford) ? 'disabled' : ''} data-select-catcher-stop="${item.min_distance_km || 3}">Auf Karte wählen (${item.cost} Tokens)</button>`
            : `<button type="button" class="btn btn-sm btn-orange btn-block" style="margin-top:10px;" ${(locked || cannotAfford || extraDisabled) ? 'disabled' : ''} data-buy-powerup="${pKey}">Kaufen (${costLabel})</button>`;

        return `
            <details class="powerup-card ${locked ? 'is-locked' : ''}" data-key="${pKey}" ${openKeys.has(pKey) ? 'open' : ''}>
                <summary>
                    <span style="font-weight:700;color:var(--vcd-petrol-dark);">${escapeHtml(item.name)}</span>
                    <span style="display:flex;gap:6px;align-items:center;flex-shrink:0;">
                        <span class="badge badge-token">${costLabel}</span>
                        <span class="badge">${item.used_count}/${item.limit || '∞'}</span>
                    </span>
                </summary>
                <div class="powerup-card-body">
                    <div style="color:var(--vcd-ink-muted);margin-bottom:6px;">${escapeHtml(item.description)}</div>
                    ${reason ? `<div style="color:var(--vcd-danger);font-weight:700;font-size:0.82rem;">⛔ ${escapeHtml(reason)}</div>` : ''}
                    ${controls}
                    ${actionBtn}
                </div>
            </details>
        `;
    }).join('');

    Object.entries(savedVals).forEach(([id, val]) => {
        const el = document.getElementById(id);
        if (el && val) el.value = val;
    });
}

// --- KONSOLIDIERTES SYNC POLLING ---
async function pollTeamSync() {
    const { ok, data } = await apiFetchJson(`/api/team/${encodeURIComponent(teamSlug)}/sync`);
    if (!ok || !data?.success) return;

    if (data.role && data.role !== currentRole) {
        window.location.reload();
        return;
    }
    if (data.now_time) timer.syncServerNow(data.now_time);

    const locState = data.locations_state || {};
    cachedTelemetryScans = locState.telemetry_scans || {};
    cachedBlockedStops = {};
    (locState.blocked_stops || []).forEach(b => { cachedBlockedStops[b.stop] = b; });
    cachedVisibleLocations = locState.locations || [];

    renderGeofences(locState.geofence_outer, locState.geofence_exclusion);
    renderTeamLocations(cachedVisibleLocations);
    renderPowerupOverlays(locState, data.powerups);
    renderAlerts(locState);

    if (currentRole === 'läufer') {
        renderRunnerStops(data.active_stops, data.bonus_stops);
    } else {
        renderCatcherAllStops();
    }

    renderLeaderboard(data.leaderboard);
    renderTeamLog(data.action_log);
    renderPendingBoxes(data.my_pending_requests, data.open_opponent_catches);
    if (cfg.powerupShopEnabled && data.powerups) {
        renderPowerupShop(data.powerups);
    }
}

// --- AKTIONEN ---
async function claimStop(stopName) {
    if (!['game', 'post_game'].includes(currentPhase)) {
        showToast('Aktion im aktuellen Spielstatus nicht möglich.', 'warn');
        return;
    }
    const { ok, data } = await apiFetchJson('/api/request_stop', {
        method: 'POST',
        body: { slug: teamSlug, stop: stopName },
    });
    if (ok && data?.success) {
        showToast(data.message || `Haltestelle "${stopName}" gemeldet.`, 'ok', 5000);
        const sel = document.getElementById('stop-select');
        if (sel) sel.value = '';
        pollTeamSync();
    } else {
        showToast(data?.error || 'Fehler beim Melden.', 'err');
    }
}

async function submitCatch(hunterId, preyId) {
    if (!['game', 'post_game'].includes(currentPhase)) {
        showToast('Fänge nur während des Spiels oder Post-Games möglich.', 'warn');
        return;
    }
    const { ok, data } = await apiFetchJson('/api/report_catch', {
        method: 'POST',
        body: { reporter_slug: teamSlug, hunter: hunterId, prey: preyId },
    });
    if (ok && data?.success) {
        showToast(data.message || 'Fang gemeldet!', 'ok', 5000);
        const s1 = document.getElementById('caught-team-select');
        const s2 = document.getElementById('caught-by-select');
        if (s1) s1.value = '';
        if (s2) s2.value = '';
        pollTeamSync();
    } else {
        showToast(data?.error || 'Fehler beim Melden.', 'err');
    }
}

async function executeBuyPowerup(pType, explicitStop = null) {
    const targetSel = document.getElementById(`pu-target-${pType}`);
    const stopSel = document.getElementById(`pu-stop-${pType}`);
    const costInput = document.getElementById(`pu-cost-${pType}`);

    const { ok, data } = await apiFetchJson('/api/powerups/buy', {
        method: 'POST',
        body: {
            slug: teamSlug,
            powerup_type: pType,
            target_team_id: targetSel ? targetSel.value || null : null,
            target_stop: explicitStop || (stopSel ? stopSel.value || null : null),
            cost: costInput ? parseInt(costInput.value, 10) : null,
        },
    });
    if (ok && data?.success) {
        showToast(data.message || 'Powerup aktiviert!', 'ok', 5000);
        isSelectingCatcherStop = false;
        pollTeamSync();
    } else {
        showToast(data?.error || 'Kauf fehlgeschlagen.', 'err');
    }
}

// Event-Delegation für Buttons auf Karte, in Bannern & im Drawer
document.addEventListener('click', async e => {
    const claimBtn = e.target.closest('[data-claim-stop]');
    if (claimBtn) {
        map.closePopup();
        claimStop(claimBtn.dataset.claimStop);
        return;
    }

    const catchPreyBtn = e.target.closest('[data-catch-prey]');
    if (catchPreyBtn) {
        map.closePopup();
        if (confirm('Möchtest du dieses Läufer-Team als gefangen melden?')) {
            submitCatch(teamId, catchPreyBtn.dataset.catchPrey);
        }
        return;
    }

    const confirmCatchBtn = e.target.closest('[data-confirm-catch-hunter]');
    if (confirmCatchBtn) {
        submitCatch(confirmCatchBtn.dataset.confirmCatchHunter, confirmCatchBtn.dataset.confirmCatchPrey);
        return;
    }

    const undoReqBtn = e.target.closest('[data-undo-req]');
    if (undoReqBtn) {
        if (!confirm('Anfrage wirklich zurückziehen?')) return;
        const { ok, data } = await apiFetchJson('/api/undo_request', {
            method: 'POST',
            body: { slug: teamSlug, request_id: undoReqBtn.dataset.undoReq },
        });
        if (ok && data?.success) { showToast('Anfrage zurückgezogen.', 'ok'); pollTeamSync(); }
        else showToast(data?.error || 'Fehler.', 'err');
        return;
    }

    const ackBtn = e.target.closest('[data-ack-id]');
    if (ackBtn) {
        const { ok, data } = await apiFetchJson('/api/powerups/acknowledge', {
            method: 'POST',
            body: { slug: teamSlug, purchase_id: ackBtn.dataset.ackId, response: ackBtn.dataset.ackResp },
        });
        if (ok && data?.success) { showToast('Bestätigung gespeichert.', 'ok'); pollTeamSync(); }
        else showToast(data?.error || 'Fehler.', 'err');
        return;
    }

    const buyPuBtn = e.target.closest('[data-buy-powerup]');
    if (buyPuBtn) {
        executeBuyPowerup(buyPuBtn.dataset.buyPowerup);
        return;
    }

    const selCmBtn = e.target.closest('[data-select-catcher-stop]');
    if (selCmBtn) {
        catcherStopMinDistanceKm = Number(selCmBtn.dataset.selectCatcherStop) || 3;
        isSelectingCatcherStop = true;
        setDrawerOpen(false);
        renderCatcherAllStops();
        pollTeamSync();
        showToast(`Wähle eine Haltestelle außerhalb des roten ${catcherStopMinDistanceKm}-km-Kreises auf der Karte!`, 'info', 6000);
        return;
    }

    const buyCmBtn = e.target.closest('[data-buy-catcher-stop]');
    if (buyCmBtn) {
        map.closePopup();
        executeBuyPowerup('catcher_stop', buyCmBtn.dataset.buyCatcherStop);
        return;
    }

    if (e.target.closest('#btn-report-admin-catch')) {
        if (!confirm('Habt ihr den Admin gerade wirklich gefangen?')) return;
        const { ok, data } = await apiFetchJson('/api/powerups/report_admin_catch', {
            method: 'POST',
            body: { slug: teamSlug },
        });
        if (ok && data?.success) { showToast(data.message, 'ok'); pollTeamSync(); }
        else showToast(data?.error || 'Fehler.', 'err');
    }
});

document.getElementById('btn-claim-stop')?.addEventListener('click', () => {
    const val = document.getElementById('stop-select')?.value;
    if (!val) { showToast('Bitte zuerst eine Haltestelle auswählen.', 'warn'); return; }
    claimStop(val);
});

document.getElementById('btn-report-catch-runner')?.addEventListener('click', () => {
    const hunter = document.getElementById('caught-by-select')?.value;
    if (!hunter) { showToast('Bitte das Fänger-Team auswählen.', 'warn'); return; }
    submitCatch(hunter, teamId);
});

document.getElementById('btn-report-catch-catcher')?.addEventListener('click', () => {
    const prey = document.getElementById('caught-team-select')?.value;
    if (!prey) { showToast('Bitte das gefangene Läufer-Team auswählen.', 'warn'); return; }
    submitCatch(teamId, prey);
});

document.getElementById('btn-save-profile')?.addEventListener('click', async () => {
    const newName = (document.getElementById('edit-team-name')?.value || '').trim();
    const newPin = (document.getElementById('edit-team-pin')?.value || '').trim();
    if (!newName) { showToast('Teamname darf nicht leer sein.', 'warn'); return; }
    const { ok, data } = await apiFetchJson('/api/update_team_profile', {
        method: 'POST',
        body: { slug: teamSlug, new_name: newName, new_pin: newPin },
    });
    if (ok && data?.success) {
        showToast('Profil gespeichert! Weiterleitung...', 'ok');
        window.location.href = apiUrl(`/team/${data.new_slug}`);
    } else {
        showToast(data?.error || 'Fehler beim Speichern.', 'err');
    }
});

// Initialisieren
renderLeaderboard(cfg.initialLeaderboard);
renderTeamLog(cfg.initialLog);
renderPendingBoxes(cfg.initialPending, cfg.initialOpponentCatches);
initTeamWebPush({ teamSlug });
pollTeamSync();
setInterval(pollTeamSync, 6000);
