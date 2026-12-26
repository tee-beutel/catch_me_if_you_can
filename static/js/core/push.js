/**
 * Web Push & PWA registration, VAPID subscription, and per-team notification filters.
 */
import { apiJson, getScriptRoot, showToast, url } from './api.js';

function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const rawData = window.atob(base64);
    return Uint8Array.from([...rawData].map((c) => c.charCodeAt(0)));
}

export function isIosWithoutStandalone() {
    const ua = navigator.userAgent || '';
    const isIos = /iPad|iPhone|iPod/.test(ua);
    const standalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
    return isIos && !standalone;
}

export async function getActivePushSubscription() {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return null;
    const reg = await navigator.serviceWorker.register(url('/sw.js'), { scope: (getScriptRoot() || '') + '/' });
    return reg.pushManager.getSubscription();
}

export async function subscribePush({ teamId = null, isAdmin = false, adminSlug = '', preferences = {} }) {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
        throw new Error('Dieser Browser unterstützt keine Web-Push-Benachrichtigungen.');
    }
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') {
        throw new Error('Benachrichtigungs-Berechtigung wurde nicht erteilt.');
    }
    const reg = await navigator.serviceWorker.register(url('/sw.js'), { scope: (getScriptRoot() || '') + '/' });
    const vapid = await apiJson('/api/push/vapid_public_key');
    const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapid.public_key),
    });
    const res = await apiJson('/api/push/subscribe', {
        method: 'POST',
        body: JSON.stringify({
            subscription: sub.toJSON(),
            team_id: teamId,
            is_admin: isAdmin,
            admin_slug: adminSlug,
            preferences,
        }),
    });
    showToast('Web-Push aktiviert!');
    return { subscription: sub, preferences: res.preferences };
}

export async function unsubscribePush() {
    const sub = await getActivePushSubscription();
    if (!sub) return;
    await apiJson('/api/push/unsubscribe', {
        method: 'POST',
        body: JSON.stringify({ endpoint: sub.endpoint }),
    });
    await sub.unsubscribe();
    showToast('Web-Push deaktiviert.');
}

export async function savePushPreferences(preferences) {
    const sub = await getActivePushSubscription();
    if (!sub) throw new Error('Bitte zuerst Push aktivieren.');
    await apiJson('/api/push/preferences', {
        method: 'POST',
        body: JSON.stringify({ endpoint: sub.endpoint, preferences }),
    });
    showToast('Push-Filter gespeichert.');
}
