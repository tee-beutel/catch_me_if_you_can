/**
 * Replay Player: Linear GPS interpolation (stops at >5 min gap), stop_lifecycle, role_lifecycle, exact ledger scores, 1x-200x speed.
 */
import { apiJson, escapeHtml, formatTime, showToast } from '../core/api.js';
import { createVcdMap, makePinIcon, renderGeofenceLayer } from '../core/map.js';

const ctx = window.REPLAY_CTX || {};
let map = null;
let geoGroup = null;
let stopsGroup = null;
let teamsGroup = null;
let replayData = null;
let currentTs = 0;
let playing = false;
let speed = 20;
let lastFrameMs = 0;
let lastShownEventId = 0;

function interpolatePos(track, ts) {
    if (!track || !track.length) return null;
    if (ts < track[0].ts) return null;
    if (ts >= track[track.length - 1].ts) {
        const last = track[track.length - 1];
        return (ts - last.ts) <= 300 ? last : null;
    }
    let lo = 0, hi = track.length - 1;
    while (lo + 1 < hi) {
        const mid = (lo + hi) >> 1;
        if (track[mid].ts <= ts) lo = mid;
        else hi = mid;
    }
    const a = track[lo];
    const b = track[hi];
    const dt = b.ts - a.ts;
    if (dt > 300) return null; // Stop interpolation at >5 min data gap
    if (dt <= 0) return a;
    const f = (ts - a.ts) / dt;
    return {
        lat: a.lat + (b.lat - a.lat) * f,
        lon: a.lon + (b.lon - a.lon) * f,
    };
}

function getTeamRoleAt(teamId, ts) {
    let role = '';
    for (const seg of (replayData.role_lifecycle || [])) {
        if (seg.team_id !== teamId) continue;
        if (seg.started_at <= ts && (seg.ended_at === null || seg.ended_at > ts)) {
            role = seg.role;
        }
    }
    return role;
}

function renderAt(ts) {
    if (!replayData) return;
    currentTs = ts;
    const slider = document.getElementById('replay-slider');
    if (slider) slider.value = String(ts);
    const clock = document.getElementById('replay-clock');
    if (clock) clock.textContent = formatTime(ts);

    // Active stops at ts
    stopsGroup.clearLayers();
    for (const sl of (replayData.stop_lifecycle || [])) {
        if (sl.activated_at <= ts && (sl.deactivated_at === null || sl.deactivated_at > ts)) {
            const cat = replayData.stops_catalog[sl.stop_name];
            if (cat) {
                L.marker([cat.lat, cat.lon], {
                    icon: makePinIcon((sl.is_bonus ? '★ ' : '') + sl.stop_name, sl.is_bonus ? '#E7D425' : '#049EAB', sl.is_bonus ? '#1A272C' : '#FFFFFF'),
                }).addTo(stopsGroup);
            }
        }
    }

    // Teams + Admin trace
    teamsGroup.clearLayers();
    for (const [tid, track] of Object.entries(replayData.tracks || {})) {
        const pos = interpolatePos(track, ts);
        if (!pos) continue;
        if (tid === '__admin__') {
            L.marker([pos.lat, pos.lon], { icon: makePinIcon('ADMIN', '#C92A2A', '#FFFFFF') }).addTo(teamsGroup);
            continue;
        }
        const t = replayData.teams[tid];
        const role = getTeamRoleAt(tid, ts);
        const bg = role === 'runner' ? '#AEC905' : role === 'catcher' ? '#EB6502' : '#4E8293';
        const fg = role === 'runner' ? '#1A272C' : '#FFFFFF';
        L.marker([pos.lat, pos.lon], { icon: makePinIcon(t ? t.display_name : tid, bg, fg) }).addTo(teamsGroup);
    }

    // Exact scores from score_events <= ts
    const scoreMap = {};
    Object.keys(replayData.teams || {}).forEach((tid) => { scoreMap[tid] = 0; });
    for (const ev of (replayData.score_events || [])) {
        if (ev.actual_at <= ts) {
            scoreMap[ev.team_id] = (scoreMap[ev.team_id] || 0) + ev.points;
        }
    }
    const board = Object.entries(scoreMap)
        .map(([tid, sc]) => ({ tid, name: replayData.teams[tid]?.display_name || tid, role: getTeamRoleAt(tid, ts), score: Math.round(sc * 100) / 100 }))
        .sort((a, b) => b.score - a.score);

    const tbody = document.getElementById('replay-board-body');
    if (tbody) {
        tbody.innerHTML = board.map((r, i) => `<tr><td>#${i + 1}</td><td>${escapeHtml(r.name)}</td><td>${escapeHtml(r.role)}</td><td><strong>${r.score}</strong></td></tr>`).join('');
    }

    // Event popup toast
    const evs = (replayData.events || []).filter((e) => e.actual_at <= ts);
    if (evs.length) {
        const latestEv = evs[evs.length - 1];
        if (latestEv.id !== lastShownEventId && Math.abs(ts - latestEv.actual_at) < 30) {
            lastShownEventId = latestEv.id;
            showToast(`${formatTime(latestEv.actual_at)}: ${latestEv.description}`);
        }
    }
}

function tick(nowMs) {
    if (playing && replayData) {
        const dt = (nowMs - lastFrameMs) / 1000.0;
        let nextTs = currentTs + dt * speed;
        if (nextTs >= replayData.t_max) {
            nextTs = replayData.t_max;
            playing = false;
            document.getElementById('btn-replay-play').textContent = 'Play';
        }
        renderAt(nextTs);
    }
    lastFrameMs = nowMs;
    requestAnimationFrame(tick);
}

async function fetchReplay() {
    const q = ctx.adminSlug ? `?admin_slug=${encodeURIComponent(ctx.adminSlug)}` : '';
    const data = await apiJson('/api/replay/data' + q);
    if (data.locked) {
        document.getElementById('replay-locked-msg').style.display = 'block';
        document.getElementById('replay-locked-msg').textContent = data.reason;
        return;
    }
    document.getElementById('replay-locked-msg').style.display = 'none';
    replayData = data;
    renderGeofenceLayer(geoGroup, data.geofence);
    const slider = document.getElementById('replay-slider');
    slider.min = String(data.t_min);
    slider.max = String(data.t_max);
    if (currentTs < data.t_min || currentTs === 0) currentTs = data.t_min;
    const catKeys = Object.keys(data.stops_catalog || {});
    if (catKeys.length) {
        const s0 = data.stops_catalog[catKeys[0]];
        map.setView([s0.lat, s0.lon], 13);
    }
    renderAt(currentTs);
}

document.addEventListener('DOMContentLoaded', () => {
    map = createVcdMap('replay-map');
    geoGroup = L.layerGroup().addTo(map);
    stopsGroup = L.layerGroup().addTo(map);
    teamsGroup = L.layerGroup().addTo(map);

    document.getElementById('btn-replay-play')?.addEventListener('click', (ev) => {
        playing = !playing;
        ev.target.textContent = playing ? 'Pause' : 'Play';
    });
    document.getElementById('replay-speed')?.addEventListener('change', (ev) => {
        speed = parseInt(ev.target.value, 10) || 20;
    });
    document.getElementById('replay-slider')?.addEventListener('input', (ev) => {
        playing = false;
        document.getElementById('btn-replay-play').textContent = 'Play';
        renderAt(parseFloat(ev.target.value));
    });

    fetchReplay().then(() => {
        if (replayData && replayData.live_mode) {
            setInterval(fetchReplay, 15000);
        }
    });
    requestAnimationFrame((t) => { lastFrameMs = t; tick(t); });
});
