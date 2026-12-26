import { apiFetchJson, apiUrl, escapeHtml, formatClock, formatStopPoints } from '../core/api.js';

const cfg = window.__REPLAY_CONFIG__;
const isAdmin = Boolean(cfg.isAdmin);
const adminSlug = cfg.adminSlug || '';
const basePoints = cfg.pointsStopReached;

const TEAM_COLORS = { fänger: '#EB6502', läufer: '#AEC905', keine: '#4E8293' };

let replayData = null;
let allStopsData = [];
let startTs = 0, endTs = 0, currentTime = 0, lastProcTime = null;
let isPlaying = false, isLiveMode = false, speed = 5, lastFrameTs = null, rafId = null;
const triggeredEvents = new Set();

const map = L.map('replay-map', { zoomControl: false }).setView([52.2649, 10.5264], 12);
L.control.zoom({ position: 'topright' }).addTo(map);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(map);

const stopsLayer = L.layerGroup().addTo(map);
const geofenceLayer = L.layerGroup().addTo(map);
const stopMarkers = {};
const teamMarkers = {};
const teamTrails = {};
let activePopup = null;
let popupTimer = null;

function formatFull(ts) {
    if (!ts) return '—';
    const d = new Date(ts);
    return `${d.toLocaleDateString('de-DE', { weekday: 'short', day: '2-digit', month: '2-digit' })} · ${formatClock(ts)}`;
}

function getPosAt(pts, t) {
    if (!pts || pts.length === 0) return null;
    if (t <= pts[0].ts) return { lat: pts[0].lat, lon: pts[0].lon, idx: 0 };
    if (t >= pts[pts.length - 1].ts) {
        const last = pts[pts.length - 1];
        return { lat: last.lat, lon: last.lon, idx: pts.length - 1 };
    }
    let lo = 0, hi = pts.length - 1;
    while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (pts[mid].ts <= t) {
            if (mid === pts.length - 1 || pts[mid + 1].ts > t) {
                const p1 = pts[mid], p2 = pts[mid + 1];
                const diff = p2.ts - p1.ts;
                if (diff <= 0 || diff > 300000) return { lat: p1.lat, lon: p1.lon, idx: mid };
                const f = (t - p1.ts) / diff;
                return { lat: p1.lat + f * (p2.lat - p1.lat), lon: p1.lon + f * (p2.lon - p1.lon), idx: mid };
            }
            lo = mid + 1;
        } else hi = mid - 1;
    }
    return null;
}

function setupTeams(teams, locations) {
    const row = document.getElementById('team-legend-row');
    row.innerHTML = '';
    Object.entries(teams || {}).forEach(([tid, td]) => {
        const m = L.marker([52.2649, 10.5264], { zIndexOffset: 2000 });
        teamMarkers[tid] = m;
        teamTrails[tid] = L.polyline([], { color: '#4E8293', weight: 3, opacity: 0.65 }).addTo(map);
        const chip = document.createElement('div');
        chip.className = 'replay-chip';
        chip.innerHTML = `<span class="map-pin-round" id="ldot-${escapeHtml(tid)}" style="width:10px;height:10px;background:#4E8293;display:inline-block;"></span><span>${escapeHtml(td.display_name)}</span><span id="lrole-${escapeHtml(tid)}" style="font-size:0.75em;color:#52606D;"></span><b id="lscore-${escapeHtml(tid)}" style="color:var(--vcd-petrol-dark);">0 Pkt.</b>`;
        chip.addEventListener('click', () => {
            if (map.hasLayer(m)) { map.setView(m.getLatLng(), Math.max(map.getZoom(), 15)); m.openPopup(); }
        });
        row.appendChild(chip);
    });

    if (replayData.admin_tracking || (locations?.__admin__?.length > 0)) {
        const admIcon = L.divIcon({
            className: 'vcd-map-icon',
            html: '<div class="map-pin-round" style="background:#f59e0b;width:24px;height:24px;border:3px solid #78350f;display:flex;align-items:center;justify-content:center;font-size:12px;">👑</div>',
            iconSize: [24, 24], iconAnchor: [12, 12],
        });
        teamMarkers.__admin__ = L.marker([52.2649, 10.5264], { icon: admIcon, zIndexOffset: 2300 }).bindPopup('<b>👑 Admin</b>');
        teamTrails.__admin__ = L.polyline([], { color: '#f59e0b', weight: 3, opacity: 0.75, dashArray: '4,4' }).addTo(map);
    }
}

function updateView(t) {
    document.getElementById('current-time-label').textContent = formatFull(t);
    const states = {};
    Object.keys(replayData.teams || {}).forEach(tid => { states[tid] = { role: 'keine', score: 0 }; });

    (replayData.role_lifecycle || []).forEach(c => {
        if (t >= c.from && (c.until === null || t < c.until) && states[c.team_id]) {
            states[c.team_id].role = c.role;
        }
    });

    // Exakte Punkte aus score_timeline (sauberes Ledger!)
    for (const se of (replayData.score_timeline || [])) {
        if (se.ts > t) break;
        if (states[se.team]) states[se.team].score += Number(se.points);
    }

    Object.entries(states).forEach(([tid, st]) => {
        const col = TEAM_COLORS[st.role] || '#4E8293';
        const scoreVal = Math.round(st.score * 100) / 100;
        const scoreStr = `${scoreVal} Pkt.`;
        const name = replayData.teams[tid]?.display_name || tid;
        const m = teamMarkers[tid];
        if (m && (m._r !== st.role || m._s !== scoreVal)) {
            m._r = st.role; m._s = scoreVal;
            m.setIcon(L.divIcon({
                className: 'vcd-map-icon',
                html: `<div style="display:flex;flex-direction:column;align-items:center;transform:translate(-50%,-100%);"><div style="background:#fff;border:2px solid ${col};padding:1px 6px;font-size:11px;font-weight:700;white-space:nowrap;">${escapeHtml(name)} (${scoreStr})</div><div class="map-pin-round" style="background:${col};width:20px;height:20px;border:3px solid #1F2933;margin-top:2px;"></div></div>`,
                iconSize: [0, 0], iconAnchor: [0, 0],
            }));
            m.bindPopup(`<b>${escapeHtml(name)}</b><br><span class="badge role-${escapeHtml(st.role)}">${escapeHtml(st.role)}</span><br><b>${scoreStr}</b>`);
        }
        teamTrails[tid]?.setStyle({ color: col, dashArray: st.role === 'fänger' ? '6,6' : null });
        const dEl = document.getElementById(`ldot-${tid}`); if (dEl) dEl.style.background = col;
        const rEl = document.getElementById(`lrole-${tid}`); if (rEl) rEl.textContent = `(${st.role.toUpperCase()})`;
        const sEl = document.getElementById(`lscore-${tid}`); if (sEl) sEl.textContent = scoreStr;
    });

    Object.entries(replayData.locations || {}).forEach(([tid, pts]) => {
        const pos = getPosAt(pts, t);
        const m = teamMarkers[tid], tr = teamTrails[tid];
        if (!m) return;
        if (pos) {
            m.setLatLng([pos.lat, pos.lon]);
            if (!map.hasLayer(m)) m.addTo(map);
            if (tr) {
                const coords = pts.slice(0, pos.idx + 1).map(p => [p.lat, p.lon]);
                coords.push([pos.lat, pos.lon]);
                tr.setLatLngs(coords);
            }
        } else {
            if (map.hasLayer(m)) map.removeLayer(m);
            tr?.setLatLngs([]);
        }
    });

    const activeNow = new Set();
    (replayData.stop_lifecycle || []).forEach(c => {
        if (t >= c.from && (c.until === null || t < c.until)) activeNow.add(c.stop_name);
    });
    Object.entries(stopMarkers).forEach(([name, m]) => {
        if (activeNow.has(name)) { if (!stopsLayer.hasLayer(m)) stopsLayer.addLayer(m); }
        else { if (stopsLayer.hasLayer(m)) stopsLayer.removeLayer(m); }
    });

    const isJump = lastProcTime !== null && Math.abs(t - lastProcTime) > 10000;
    (replayData.events || []).forEach(ev => {
        const k = ev.id || `${ev.type}_${ev.ts}`;
        if (ev.ts <= t) {
            if (!triggeredEvents.has(k)) {
                triggeredEvents.add(k);
                if (!isJump && ['stop', 'catch', 'system', 'powerup', 'admin_catch'].includes(ev.type)) {
                    showEventVisual(ev);
                }
            }
        } else triggeredEvents.delete(k);
    });
    lastProcTime = t;
}

function showEventVisual(ev) {
    const stack = document.getElementById('replay-toast-stack');
    if (stack && window.innerWidth > 768) {
        const card = document.createElement('div');
        card.className = 'vcd-toast';
        card.innerHTML = `<div><div style="font-size:0.74rem;color:#CBD5E1;">${formatClock(ev.ts)}</div><div>${escapeHtml(ev.desc)}</div></div>`;
        stack.appendChild(card);
        setTimeout(() => card.remove(), 3500);
    }
    if (ev.lat && ev.lon) {
        if (popupTimer) clearTimeout(popupTimer);
        if (activePopup) map.closePopup(activePopup);
        activePopup = L.popup({ autoClose: true }).setLatLng([ev.lat, ev.lon])
            .setContent(`<div style="text-align:center;"><b>${escapeHtml(ev.desc)}</b><div style="font-size:0.8em;color:#52606D;">${formatClock(ev.ts)}</div></div>`)
            .openOn(map);
        popupTimer = setTimeout(() => { if (activePopup) { map.closePopup(activePopup); activePopup = null; } }, 3000);
    }
}

function setPlayingUI() {
    const btn = document.getElementById('btn-play-pause');
    btn.textContent = isPlaying ? '⏸ Pause' : '▶ Play';
    btn.className = `btn btn-sm ${isPlaying ? 'btn-orange' : 'btn-petrol'}`;
}

function disableLive() {
    isLiveMode = false;
    const b = document.getElementById('btn-live');
    if (b) b.className = 'btn btn-sm btn-neutral';
}

function pause() {
    disableLive();
    isPlaying = false;
    setPlayingUI();
    if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
}

function play() {
    if (!replayData) return;
    if (currentTime >= endTs && !isLiveMode) seekTo(startTs);
    isPlaying = true;
    lastFrameTs = performance.now();
    setPlayingUI();
    const frame = now => {
        if (!isPlaying) return;
        const dt = now - lastFrameTs;
        lastFrameTs = now;
        if (dt > 0 && dt < 1000) {
            currentTime += dt * speed;
            if (currentTime >= endTs) {
                currentTime = endTs;
                document.getElementById('time-slider').value = Math.floor(currentTime);
                updateView(currentTime);
                if (!isLiveMode) { pause(); return; }
            } else {
                document.getElementById('time-slider').value = Math.floor(currentTime);
                updateView(currentTime);
            }
        }
        rafId = requestAnimationFrame(frame);
    };
    rafId = requestAnimationFrame(frame);
}

function seekTo(t) {
    disableLive();
    currentTime = Math.max(startTs, Math.min(endTs, t));
    document.getElementById('time-slider').value = Math.floor(currentTime);
    triggeredEvents.clear();
    (replayData?.events || []).forEach(ev => { if (ev.ts <= currentTime) triggeredEvents.add(ev.id || `${ev.type}_${ev.ts}`); });
    updateView(currentTime);
}

document.getElementById('btn-play-pause')?.addEventListener('click', () => (isPlaying ? pause() : play()));
document.getElementById('btn-to-start')?.addEventListener('click', () => seekTo(startTs));
document.getElementById('btn-to-end')?.addEventListener('click', () => seekTo(endTs));
document.getElementById('btn-back-30')?.addEventListener('click', () => seekTo(currentTime - 30000));
document.getElementById('btn-fwd-30')?.addEventListener('click', () => seekTo(currentTime + 30000));
document.getElementById('time-slider')?.addEventListener('input', e => seekTo(Number(e.target.value)));

document.querySelectorAll('[data-speed]').forEach(btn => {
    btn.addEventListener('click', () => {
        disableLive();
        speed = Number(btn.dataset.speed);
        document.querySelectorAll('[data-speed]').forEach(b => b.classList.toggle('btn-petrol', b === btn));
        document.querySelectorAll('[data-speed]').forEach(b => b.classList.toggle('btn-outline', b !== btn));
    });
});

document.getElementById('btn-live')?.addEventListener('click', () => {
    isLiveMode = true;
    speed = 1;
    const b = document.getElementById('btn-live');
    if (b) b.className = 'btn btn-sm btn-danger';
    currentTime = endTs;
    document.getElementById('time-slider').value = Math.floor(currentTime);
    updateView(currentTime);
    if (!isPlaying) play();
});

document.addEventListener('keydown', e => {
    if (e.code === 'Space' && !['INPUT', 'TEXTAREA'].includes(e.target.tagName)) {
        e.preventDefault();
        isPlaying ? pause() : play();
    }
});

// Initialisieren
(async () => {
    const stopsUrl = isAdmin ? `/api/all_stops?admin_slug=${encodeURIComponent(adminSlug)}` : '/api/all_stops?replay=1';
    const sRes = await apiFetchJson(stopsUrl);
    if (sRes.ok && Array.isArray(sRes.data)) {
        allStopsData = sRes.data;
        sRes.data.forEach(s => {
            const col = s.factor > 1 ? '#EB6502' : (s.factor < 1 ? '#4E8293' : '#049EAB');
            const icon = L.divIcon({
                className: 'vcd-map-icon',
                html: `<div class="map-pin-round" style="background:${col};width:14px;height:14px;border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,0.4);"></div>`,
                iconSize: [14, 14], iconAnchor: [7, 7],
            });
            stopMarkers[s.name] = L.marker([s.lat, s.lon], { icon }).bindPopup(`<b>${escapeHtml(s.name)}</b><br>${formatStopPoints(s.factor, basePoints)}`);
        });
    }

    const rUrl = isAdmin ? `/api/replay_data?admin=${encodeURIComponent(adminSlug)}` : '/api/replay_data';
    const rRes = await apiFetchJson(rUrl);
    document.getElementById('loading-overlay').style.display = 'none';
    if (!rRes.ok || rRes.data?.error) {
        document.getElementById('current-time-label').textContent = rRes.data?.error || 'Replay nicht verfügbar.';
        return;
    }

    replayData = rRes.data;
    startTs = Number(replayData.start_ts);
    endTs = Number(replayData.end_ts);
    currentTime = startTs;

    if (replayData.geofence_outer?.length >= 3) {
        L.polygon(replayData.geofence_outer, { color: '#EB6502', weight: 3, fill: false }).addTo(geofenceLayer);
    }
    (replayData.geofence_exclusion || []).forEach(z => {
        if (z?.length >= 3) L.polygon(z, { color: '#C81E1E', weight: 2, fillColor: 'url(#red-hatch)', fillOpacity: 1 }).addTo(geofenceLayer);
    });

    const slider = document.getElementById('time-slider');
    slider.min = startTs; slider.max = endTs; slider.value = startTs; slider.disabled = false;
    document.getElementById('start-time-label').textContent = formatClock(startTs);
    document.getElementById('end-time-label').textContent = formatClock(endTs);

    setupTeams(replayData.teams, replayData.locations);
    const bounds = allStopsData.map(s => [s.lat, s.lon]);
    if (bounds.length) map.fitBounds(bounds, { padding: [40, 40], maxZoom: 15 });
    updateView(currentTime);

    if (isAdmin && !['finished', 'post_game'].includes(cfg.phase)) {
        setInterval(async () => {
            const u = await apiFetchJson(rUrl);
            if (u.ok && u.data && !u.data.error) {
                replayData = u.data;
                endTs = Number(u.data.end_ts);
                slider.max = endTs;
                document.getElementById('end-time-label').textContent = formatClock(endTs);
                updateView(currentTime);
            }
        }, 15000);
    }
})();
