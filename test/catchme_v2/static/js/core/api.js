/** Zentrale API-, Subpfad-, Escaping-, Geo- und Toast-Hilfsfunktionen. */

export function getAppPrefix() {
    const raw = typeof window.__APP_PREFIX__ === 'string' ? window.__APP_PREFIX__ : '';
    return raw.replace(/\/+$/, '');
}

export function apiUrl(path) {
    if (typeof path !== 'string') return path;
    if (/^https?:\/\//i.test(path)) return path;
    const prefix = getAppPrefix();
    const clean = path.startsWith('/') ? path : '/' + path;
    if (!prefix) return clean;
    if (clean === prefix || clean.startsWith(prefix + '/')) return clean;
    return prefix + clean;
}

export async function apiFetchJson(path, options = {}) {
    const opts = { ...options };
    if (opts.body && typeof opts.body === 'object' && !(opts.body instanceof FormData)) {
        opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
        opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(apiUrl(path), opts);
    let data = null;
    try {
        data = await resp.json();
    } catch {
        data = { success: false, error: `HTTP ${resp.status}` };
    }
    return { ok: resp.ok, status: resp.status, data };
}

export function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

export function formatDurationMs(diffMs) {
    const totalSec = Math.max(0, Math.floor(diffMs / 1000));
    const s = totalSec % 60;
    const m = Math.floor(totalSec / 60) % 60;
    const h = Math.floor(totalSec / 3600);
    return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function formatCountdownSec(sec) {
    if (sec === null || sec === undefined) return '';
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, '0')}`;
}

export function formatClock(isoOrMs) {
    if (!isoOrMs) return '--:--';
    const d = typeof isoOrMs === 'number' ? new Date(isoOrMs) : new Date(isoOrMs);
    if (Number.isNaN(d.getTime())) return String(isoOrMs);
    return d.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit', second: '2-digit' }) + ' Uhr';
}

export function formatTimeAgo(updatedEpochSec, nowMs) {
    const diffSec = Math.max(0, Math.floor((nowMs - updatedEpochSec * 1000) / 1000));
    if (diffSec < 60) return `vor ${diffSec} Sek.`;
    if (diffSec < 3600) return `vor ${Math.floor(diffSec / 60)} Min.`;
    const h = Math.floor(diffSec / 3600);
    const m = Math.floor((diffSec % 3600) / 60);
    return `vor ${h} Std. ${m} Min.`;
}

export function formatStopPoints(factor, basePoints) {
    const pts = Number((Number(factor) * Number(basePoints)).toFixed(2));
    return `${pts} ${pts === 1 ? 'Punkt' : 'Punkte'}`;
}

export function haversineMeters(lat1, lon1, lat2, lon2) {
    const R = 6371000;
    const toRad = d => (d * Math.PI) / 180;
    const phi1 = toRad(lat1);
    const phi2 = toRad(lat2);
    const dphi = toRad(lat2 - lat1);
    const dlam = toRad(lon2 - lon1);
    const a = Math.sin(dphi / 2) ** 2 + Math.cos(phi1) * Math.cos(phi2) * Math.sin(dlam / 2) ** 2;
    return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
}

export function showToast(message, type = 'info', durationMs = 4000) {
    let root = document.getElementById('vcd-toast-root');
    if (!root) {
        root = document.createElement('div');
        root.id = 'vcd-toast-root';
        root.className = 'vcd-toast-root';
        document.body.appendChild(root);
    }
    const el = document.createElement('div');
    el.className = `vcd-toast vcd-toast--${type}`;
    el.innerHTML = `<span>${escapeHtml(message)}</span><button type="button" class="vcd-toast-close" aria-label="Schließen">&times;</button>`;
    el.querySelector('.vcd-toast-close').addEventListener('click', () => el.remove());
    root.appendChild(el);
    if (durationMs > 0) {
        setTimeout(() => el.remove(), durationMs);
    }
}

export function copyTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    ta.remove();
    return Promise.resolve(ok);
}
