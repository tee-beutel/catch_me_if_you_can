/**
 * Core API, subpath-aware URL helper, ETag polling, HTML escaping, and toast notifications.
 */

export function getScriptRoot() {
    const meta = document.querySelector('meta[name="script-root"]');
    if (!meta) return '';
    const val = (meta.getAttribute('content') || '').trim();
    return val === '/' ? '' : val.replace(/\/+$/, '');
}

export function url(path) {
    const root = getScriptRoot();
    const cleanPath = path.startsWith('/') ? path : '/' + path;
    return root + cleanPath;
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

export function showToast(message, isError = false) {
    let container = document.getElementById('vcd-toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'vcd-toast-container';
        container.className = 'vcd-toast-container';
        document.body.appendChild(container);
    }
    const el = document.createElement('div');
    el.className = 'vcd-toast' + (isError ? ' vcd-toast--error' : '');
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 4200);
}

export async function apiJson(path, options = {}) {
    const opts = {
        headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
        ...options,
    };
    const resp = await fetch(url(path), opts);
    let data = null;
    try {
        data = await resp.json();
    } catch (_) {
        data = null;
    }
    if (!resp.ok) {
        const msg = (data && data.error) ? data.error : `HTTP ${resp.status}`;
        throw new Error(msg);
    }
    return data;
}

const etagMap = new Map();

export async function syncPoll(path) {
    const headers = {};
    const prevEtag = etagMap.get(path);
    if (prevEtag) headers['If-None-Match'] = prevEtag;
    const resp = await fetch(url(path), { headers });
    if (resp.status === 304) return { changed: false, data: null };
    if (!resp.ok) throw new Error(`Sync HTTP ${resp.status}`);
    const newEtag = resp.headers.get('ETag');
    if (newEtag) etagMap.set(path, newEtag);
    const data = await resp.json();
    return { changed: true, data };
}

export function formatTime(epochSec) {
    if (!epochSec) return '—';
    return new Date(epochSec * 1000).toLocaleTimeString('de-DE', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
    });
}

export function formatDuration(totalSec) {
    if (totalSec === null || totalSec === undefined) return '--:--';
    const s = Math.max(0, Math.floor(totalSec));
    const hrs = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const secs = s % 60;
    const pad = (n) => String(n).padStart(2, '0');
    return hrs > 0 ? `${pad(hrs)}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}
