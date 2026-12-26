/** Web-Push Registrierung, Präferenz-Synchronisation und Testversand. */
import { apiFetchJson, apiUrl, showToast } from './api.js';

function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = window.atob(base64);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; ++i) out[i] = raw.charCodeAt(i);
    return out;
}

export function initTeamWebPush({ teamSlug }) {
    let currentSub = null;
    const badge = document.getElementById('push-status-badge');
    const btnEnable = document.getElementById('btn-enable-push');
    const btnTest = document.getElementById('btn-test-push');
    const prefBoxes = document.querySelectorAll('.push-pref-cb');

    function collectPrefs() {
        const prefs = {};
        prefBoxes.forEach(cb => { prefs[cb.dataset.pref] = cb.checked; });
        return prefs;
    }

    function setBadge(state, text) {
        if (!badge) return;
        badge.className = 'badge';
        if (state === 'active') {
            badge.textContent = 'Aktiv';
            badge.classList.add('badge-ok');
            if (btnEnable) btnEnable.textContent = 'Push-Abo aktualisieren';
        } else if (state === 'blocked') {
            badge.textContent = 'Blockiert';
            badge.classList.add('badge-danger');
        } else if (state === 'unsupported') {
            badge.textContent = text || 'PWA/HTTPS nötig';
            badge.classList.add('badge-catcher');
        } else {
            badge.textContent = 'Deaktiviert';
        }
    }

    async function checkState() {
        if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
            setBadge('unsupported', 'PWA/HTTPS nötig');
            return;
        }
        if (Notification.permission === 'denied') {
            setBadge('blocked');
            return;
        }
        try {
            const reg = await navigator.serviceWorker.register(apiUrl('/sw.js'), { scope: apiUrl('/') });
            const sub = await reg.pushManager.getSubscription();
            if (sub) {
                currentSub = sub;
                setBadge('active');
            } else {
                setBadge('inactive');
            }
        } catch {
            setBadge('inactive');
        }
    }

    async function enablePush() {
        if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
            showToast('Web-Push wird hier nicht unterstützt (auf iPhone zuerst über Teilen -> Zum Home-Bildschirm).', 'warn', 6000);
            return;
        }
        try {
            const perm = await Notification.requestPermission();
            if (perm !== 'granted') {
                setBadge(perm === 'denied' ? 'blocked' : 'inactive');
                showToast('Benachrichtigungen wurden nicht erlaubt.', 'warn');
                return;
            }
            const reg = await navigator.serviceWorker.register(apiUrl('/sw.js'), { scope: apiUrl('/') });
            await navigator.serviceWorker.ready;
            const keyRes = await apiFetchJson('/api/push/public_key');
            if (!keyRes.ok || !keyRes.data?.public_key) {
                showToast('VAPID Public Key konnte nicht geladen werden.', 'err');
                return;
            }
            const sub = await reg.pushManager.subscribe({
                userVisibleOnly: true,
                applicationServerKey: urlBase64ToUint8Array(keyRes.data.public_key),
            });
            currentSub = sub;
            const saveRes = await apiFetchJson('/api/push/subscribe', {
                method: 'POST',
                body: { slug: teamSlug, subscription: sub.toJSON(), preferences: collectPrefs() },
            });
            if (saveRes.ok && saveRes.data?.success) {
                setBadge('active');
                showToast('Browser-Benachrichtigungen aktiviert!', 'ok');
            } else {
                showToast(saveRes.data?.error || 'Fehler beim Speichern des Push-Abos.', 'err');
            }
        } catch (err) {
            showToast(`Push-Aktivierung fehlgeschlagen: ${err.message || err}`, 'err');
        }
    }

    async function sendTest() {
        const res = await apiFetchJson('/api/push/test', {
            method: 'POST',
            body: { slug: teamSlug, endpoint: currentSub ? currentSub.endpoint : null },
        });
        if (res.ok && res.data?.success) {
            showToast(`Testbenachrichtigung an ${res.data.sent} Gerät(e) gesendet.`, 'ok');
        } else {
            showToast(res.data?.error || 'Bitte zuerst Browser-Benachrichtigungen aktivieren.', 'warn');
        }
    }

    async function savePrefs() {
        const res = await apiFetchJson('/api/push/preferences', {
            method: 'POST',
            body: { slug: teamSlug, preferences: collectPrefs() },
        });
        if (res.ok && res.data?.success) {
            showToast('Benachrichtigungs-Filter gespeichert.', 'ok', 2200);
        }
    }

    if (btnEnable) btnEnable.addEventListener('click', enablePush);
    if (btnTest) btnTest.addEventListener('click', sendTest);
    prefBoxes.forEach(cb => cb.addEventListener('change', savePrefs));
    checkState();
}
