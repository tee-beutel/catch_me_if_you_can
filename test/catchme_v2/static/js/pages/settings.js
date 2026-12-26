import { apiFetchJson, apiUrl, escapeHtml, showToast } from '../core/api.js';

const cfg = window.__SETTINGS_CONFIG__;
const adminSlug = cfg.adminSlug;
let allNextbikeCities = [];
let selectedNextbikeCities = [...(cfg.nextbikeCities || [])];
let availableLogos = [...(cfg.availableLogos || [])];

// --- KATEGORIE-TABS ---
document.querySelectorAll('.vcd-tab-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        const target = btn.dataset.tab;
        document.querySelectorAll('.vcd-tab-btn').forEach(b => b.classList.toggle('is-active', b === btn));
        document.querySelectorAll('.vcd-tab-panel').forEach(p => p.classList.toggle('is-active', p.id === `panel-${target}`));
    });
});

// --- AUTO-CALCULATE STOPS TOGGLE ---
function syncCalculatedFields() {
    const auto = document.getElementById('auto_calculate_stops')?.checked;
    const t = document.getElementById('target_stops');
    const h = document.getElementById('max_history');
    if (t) t.disabled = Boolean(auto);
    if (h) h.disabled = Boolean(auto);
}
document.getElementById('auto_calculate_stops')?.addEventListener('change', syncCalculatedFields);
syncCalculatedFields();

// --- ADMIN TRACCAR BOX TOGGLE ---
function syncAdminTraccarBox() {
    const cb = document.getElementById('share_admin_location');
    const box = document.getElementById('admin-traccar-box');
    if (box) box.style.display = cb?.checked ? 'block' : 'none';
}
document.getElementById('share_admin_location')?.addEventListener('change', syncAdminTraccarBox);
syncAdminTraccarBox();

// --- GEOFENCE VERFÜGBARKEIT PRÜFEN ---
async function checkGeofenceAvailability() {
    const ds = document.getElementById('active_stops_dataset')?.value;
    const toggle = document.getElementById('enable_geofences');
    const help = document.getElementById('geofence_toggle_help');
    if (!ds || !toggle || !help) return;

    const { ok, data } = await apiFetchJson(`/api/stop_dataset/${encodeURIComponent(ds)}?admin_slug=${encodeURIComponent(adminSlug)}`);
    if (!ok || !data) return;

    const hasOuter = Array.isArray(data._geofence_outer) && data._geofence_outer.length >= 3;
    const hasExcl = Array.isArray(data._geofence_exclusion) && data._geofence_exclusion.length > 0;
    if (!hasOuter && !hasExcl) {
        toggle.disabled = true;
        toggle.checked = false;
        help.textContent = 'Der gewählte Datensatz enthält keine Geofences. Lege sie zuerst im Haltestellen-Editor an.';
    } else {
        toggle.disabled = false;
        const parts = [];
        if (hasOuter) parts.push('Spielfeldbegrenzung vorhanden');
        if (hasExcl) parts.push(`${data._geofence_exclusion.length} Sperrzone(n)`);
        help.textContent = `Überwacht per GPS Spielfeldgrenzen & Sperrzonen (${parts.join(', ')}).`;
    }
}
document.getElementById('active_stops_dataset')?.addEventListener('change', () => {
    checkGeofenceAvailability();
    loadNextbikeCities();
});
checkGeofenceAvailability();

// --- DYNAMISCHE LOGO-VERWALTUNG (Ordner static/logos/) ---
function updateLogoPreviews() {
    ['header', 'header_dark', 'startpage', 'pwa_icon'].forEach(slot => {
        const sel = document.getElementById(`logo_slot_${slot}`);
        const img = document.getElementById(`logo_preview_${slot}`);
        if (!sel || !img) return;
        const fn = sel.value;
        if (fn) {
            img.src = apiUrl(`/static/logos/${encodeURIComponent(fn)}`);
            img.style.display = 'block';
        } else {
            img.style.display = 'none';
        }
    });
}

function renderLogoSelectsAndGallery() {
    ['header', 'header_dark', 'startpage', 'pwa_icon'].forEach(slot => {
        const sel = document.getElementById(`logo_slot_${slot}`);
        if (!sel) return;
        const prev = sel.value;
        sel.innerHTML = availableLogos.map(l =>
            `<option value="${escapeHtml(l.filename)}">${escapeHtml(l.filename)} (${l.size_kb} KB)</option>`
        ).join('');
        if (prev && availableLogos.some(l => l.filename === prev)) {
            sel.value = prev;
        }
    });
    updateLogoPreviews();

    const gallery = document.getElementById('logo-folder-gallery');
    if (!gallery) return;
    if (availableLogos.length === 0) {
        gallery.innerHTML = '<div class="form-help">Keine Bilddateien im Ordner <code>static/logos/</code> gefunden.</div>';
        return;
    }
    gallery.innerHTML = availableLogos.map(l => `
        <div class="logo-gallery-item">
            <div class="logo-gallery-thumb">
                <img src="${apiUrl('/static/logos/' + encodeURIComponent(l.filename))}" alt="${escapeHtml(l.filename)}">
            </div>
            <div style="font-size:0.78rem;font-weight:700;word-break:break-all;">${escapeHtml(l.filename)}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.74rem;color:var(--vcd-ink-muted);">
                <span>${l.size_kb} KB</span>
                <button type="button" class="btn btn-sm btn-danger" data-delete-logo="${escapeHtml(l.filename)}">Löschen</button>
            </div>
        </div>
    `).join('');
}

async function refreshLogosFromFolder() {
    const { ok, data } = await apiFetchJson(`/api/logos?admin_slug=${encodeURIComponent(adminSlug)}`);
    if (ok && data?.success) {
        availableLogos = data.logos || [];
        renderLogoSelectsAndGallery();
        showToast(`${availableLogos.length} Logo(s) aus static/logos/ eingelesen.`, 'ok', 2500);
    } else {
        showToast(data?.error || 'Logos konnten nicht geladen werden.', 'err');
    }
}

document.getElementById('btn-refresh-logos')?.addEventListener('click', refreshLogosFromFolder);
['header', 'header_dark', 'startpage', 'pwa_icon'].forEach(slot => {
    document.getElementById(`logo_slot_${slot}`)?.addEventListener('change', updateLogoPreviews);
});

document.getElementById('btn-upload-logo')?.addEventListener('click', async () => {
    const fileInput = document.getElementById('logo-upload-input');
    const file = fileInput?.files?.[0];
    if (!file) { showToast('Bitte zuerst eine Bilddatei auswählen.', 'warn'); return; }
    const fd = new FormData();
    fd.append('admin_slug', adminSlug);
    fd.append('file', file);
    const { ok, data } = await apiFetchJson('/api/logos/upload', { method: 'POST', body: fd });
    if (ok && data?.success) {
        availableLogos = data.logos || [];
        renderLogoSelectsAndGallery();
        fileInput.value = '';
        showToast(`Logo "${data.filename}" hochgeladen.`, 'ok');
    } else {
        showToast(data?.error || 'Upload fehlgeschlagen.', 'err');
    }
});

document.addEventListener('click', async e => {
    const delLogo = e.target.closest('[data-delete-logo]');
    if (delLogo) {
        const fn = delLogo.dataset.deleteLogo;
        if (!confirm(`Logo "${fn}" wirklich aus static/logos/ löschen?`)) return;
        const { ok, data } = await apiFetchJson('/api/logos/delete', {
            method: 'POST',
            body: { admin_slug: adminSlug, filename: fn },
        });
        if (ok && data?.success) {
            showToast(`Logo "${fn}" gelöscht.`, 'ok');
            refreshLogosFromFolder();
        } else {
            showToast(data?.error || 'Fehler beim Löschen.', 'err');
        }
    }
});
renderLogoSelectsAndGallery();

// --- TEAM-ZEILEN ---
document.getElementById('btn-add-team')?.addEventListener('click', () => {
    const container = document.getElementById('teams-container');
    if (!container) return;
    const used = new Set();
    container.querySelectorAll('.t-id').forEach(inp => {
        const m = inp.value.match(/Team\s+(\d+)/);
        if (m) used.add(parseInt(m[1], 10));
    });
    let num = 1;
    while (used.has(num)) num++;
    const tid = `Team ${num}`;
    const pin = String(Math.floor(1000 + Math.random() * 9000));
    const row = document.createElement('div');
    row.className = 'team-edit-row';
    row.innerHTML = `
        <b>${escapeHtml(tid)}</b>
        <input type="hidden" class="t-id" value="${escapeHtml(tid)}">
        <input type="text" class="t-new-name" value="${escapeHtml(tid)}" placeholder="Teamname">
        <select class="t-role">
            <option value="keine">Keine</option>
            <option value="läufer">Läufer</option>
            <option value="fänger">Fänger</option>
        </select>
        <input type="text" class="t-pin" value="${pin}" placeholder="PIN">
        <label class="check-row" style="margin:0;"><input type="checkbox" class="t-active" checked><span>Aktiv</span></label>
        <button type="button" class="btn btn-sm btn-danger" onclick="this.parentElement.remove();">✕</button>
    `;
    container.appendChild(row);
});

// --- NEXTBIKE STÄDTE ---
function isNbSelected(uid) {
    return selectedNextbikeCities.some(c => Number(c.uid) === Number(uid));
}

function toggleNbCity(city) {
    const idx = selectedNextbikeCities.findIndex(c => Number(c.uid) === Number(city.uid));
    if (idx >= 0) selectedNextbikeCities.splice(idx, 1);
    else {
        selectedNextbikeCities.push({
            uid: Number(city.uid),
            name: city.name,
            system_name: city.system_name || '',
            domain: city.domain || '',
            lat: Number(city.lat),
            lon: Number(city.lng !== undefined ? city.lng : city.lon),
        });
    }
    renderNextbikeUI();
}

function renderNextbikeUI() {
    const chipsEl = document.getElementById('nextbike-selected-chips');
    const warnEl = document.getElementById('nextbike-distance-warning');
    const nearestEl = document.getElementById('nextbike-nearest-list');

    if (chipsEl) {
        if (selectedNextbikeCities.length === 0) {
            chipsEl.innerHTML = '<span class="form-help">Keine Nextbike-Stadt gewählt (Nextbike-Layer inaktiv).</span>';
        } else {
            chipsEl.innerHTML = selectedNextbikeCities.map(c => {
                const match = allNextbikeCities.find(x => Number(x.uid) === Number(c.uid));
                const dTxt = match ? ` · ${match.distance_km.toFixed(1)} km` : '';
                return `<span class="badge" style="background:var(--vcd-nextbike);padding:5px 9px;">🚲 ${escapeHtml(c.name)}${dTxt} <button type="button" data-rm-nb="${Number(c.uid)}" style="background:none;border:none;color:#fff;cursor:pointer;font-weight:900;margin-left:4px;">✕</button></span>`;
            }).join(' ');
        }
    }

    if (warnEl) {
        const far = selectedNextbikeCities
            .map(c => ({ c, m: allNextbikeCities.find(x => Number(x.uid) === Number(c.uid)) }))
            .filter(x => x.m && x.m.distance_km > 250)
            .map(x => `${x.c.name} (${Math.round(x.m.distance_km)} km)`);
        warnEl.style.display = far.length ? 'block' : 'none';
        if (far.length) warnEl.textContent = `⚠️ Hinweis: Folgende Nextbike-Standorte sind > 250 km vom Datensatz entfernt: ${far.join(', ')}`;
    }

    const buildItem = c => `
        <label class="check-row" style="padding:6px 8px;border:1px solid var(--vcd-border);background:var(--vcd-petrol-5);font-size:0.85rem;">
            <input type="checkbox" data-nb-uid="${Number(c.uid)}" ${isNbSelected(c.uid) ? 'checked' : ''}>
            <span><b>${escapeHtml(c.name)}</b>${c.system_name ? ` (${escapeHtml(c.system_name)})` : ''} – <b style="color:var(--vcd-nextbike);">${c.distance_km.toFixed(1)} km</b></span>
        </label>
    `;

    if (nearestEl) {
        nearestEl.innerHTML = allNextbikeCities.length
            ? allNextbikeCities.slice(0, 8).map(buildItem).join('')
            : '<span class="form-help">Keine Nextbike-Daten geladen.</span>';
    }
    renderNextbikeSearch();
}

function renderNextbikeSearch() {
    const q = (document.getElementById('nextbike-search-input')?.value || '').trim().toLowerCase();
    const resEl = document.getElementById('nextbike-search-results');
    if (!resEl) return;
    if (!q) { resEl.innerHTML = ''; return; }
    const matches = allNextbikeCities.filter(c =>
        (c.name || '').toLowerCase().includes(q) || (c.system_name || '').toLowerCase().includes(q)
    ).slice(0, 24);
    resEl.innerHTML = matches.length
        ? matches.map(c => `
            <label class="check-row" style="padding:6px 8px;border:1px solid var(--vcd-border);background:var(--vcd-surface);font-size:0.85rem;">
                <input type="checkbox" data-nb-uid="${Number(c.uid)}" ${isNbSelected(c.uid) ? 'checked' : ''}>
                <span><b>${escapeHtml(c.name)}</b> (${escapeHtml(c.system_name || '')}) – ${c.distance_km.toFixed(1)} km</span>
            </label>
        `).join('')
        : '<span class="form-help">Keine passende Stadt gefunden.</span>';
}

document.getElementById('nextbike-search-input')?.addEventListener('input', renderNextbikeSearch);
document.addEventListener('change', e => {
    const cb = e.target.closest('input[data-nb-uid]');
    if (cb) {
        const found = allNextbikeCities.find(c => Number(c.uid) === Number(cb.dataset.nbUid));
        if (found) toggleNbCity(found);
    }
});
document.addEventListener('click', e => {
    const rm = e.target.closest('[data-rm-nb]');
    if (rm) {
        selectedNextbikeCities = selectedNextbikeCities.filter(c => Number(c.uid) !== Number(rm.dataset.rmNb));
        renderNextbikeUI();
    }
});

async function loadNextbikeCities() {
    const ds = document.getElementById('active_stops_dataset')?.value || '';
    const { ok, data } = await apiFetchJson(`/api/nextbike/cities?admin_slug=${encodeURIComponent(adminSlug)}&dataset=${encodeURIComponent(ds)}`);
    if (ok && data?.success && Array.isArray(data.cities)) {
        allNextbikeCities = data.cities;
        renderNextbikeUI();
    }
}
loadNextbikeCities();

// --- TELEGRAM EMPFÄNGER ---
document.getElementById('btn-clear-tg-token')?.addEventListener('click', () => {
    document.getElementById('clear_telegram_token').value = 'true';
    const box = document.getElementById('saved-token-box');
    if (box) box.style.display = 'none';
    showToast('Token wird beim Speichern entfernt.', 'warn');
});

function addTelegramRow() {
    const nameIn = document.getElementById('add_tg_chat_name');
    const idIn = document.getElementById('add_tg_chat_id');
    const cid = (idIn?.value || '').trim();
    if (!cid) { showToast('Bitte gültige Chat-ID eingeben.', 'warn'); return; }
    const list = document.getElementById('telegram-chats-list');
    const cname = (nameIn?.value || '').trim() || `Empfänger ${list.children.length + 1}`;
    const masked = cid.length > 5 ? `${cid.slice(0, 2)}••••${cid.slice(-3)}` : '••••';

    const row = document.createElement('div');
    row.className = 'tg-chat-new';
    row.dataset.chatId = cid;
    row.style.cssText = 'display:grid;grid-template-columns:1.5fr 1fr auto;gap:8px;margin-bottom:8px;align-items:center;';
    row.innerHTML = `
        <input type="text" class="tg-chat-name" value="${escapeHtml(cname)}">
        <span class="debug-code" style="text-align:center;padding:8px;">Neu: ${escapeHtml(masked)}</span>
        <button type="button" class="btn btn-sm btn-danger" onclick="this.parentElement.remove();">Entfernen</button>
    `;
    list.appendChild(row);
    nameIn.value = '';
    idIn.value = '';
}
document.getElementById('btn-add-tg-chat')?.addEventListener('click', addTelegramRow);

// --- SPEICHERN ---
document.getElementById('btn-save-settings')?.addEventListener('click', async () => {
    const activeDs = document.getElementById('active_stops_dataset').value;
    if (activeDs !== cfg.initialDataset) {
        if (!confirm(`Haltestellen-Datensatz von "${cfg.initialDataset}" auf "${activeDs}" ändern? Aktive Haltestellen werden neu gewürfelt.`)) {
            return;
        }
    }

    if ((document.getElementById('add_tg_chat_id')?.value || '').trim()) {
        addTelegramRow();
    }

    const teamsList = [];
    document.querySelectorAll('#teams-container .team-edit-row').forEach(row => {
        teamsList.push({
            team_id: row.querySelector('.t-id').value,
            new_name: row.querySelector('.t-new-name').value,
            role: row.querySelector('.t-role').value,
            pin: row.querySelector('.t-pin').value,
            active: row.querySelector('.t-active').checked,
        });
    });

    const catalogPayload = {};
    document.querySelectorAll('.powerup-cfg-card').forEach(card => {
        const key = card.dataset.key;
        const entry = {
            enabled: card.querySelector('.pu-enabled').checked,
            cost: parseInt(card.querySelector('.pu-cost').value, 10) || 0,
            duration_min: parseInt(card.querySelector('.pu-duration').value, 10) || 0,
            cooldown_min: parseInt(card.querySelector('.pu-cooldown').value, 10) || 0,
            limit: parseInt(card.querySelector('.pu-limit').value, 10) || 0,
            endgame_lock_min: parseInt(card.querySelector('.pu-endgame-lock').value, 10) || 0,
        };
        const minC = card.querySelector('.pu-min-cost');
        const maxC = card.querySelector('.pu-max-cost');
        const ext = card.querySelector('.pu-extra-points');
        if (minC) entry.min_cost = parseInt(minC.value, 10) || 5;
        if (maxC) entry.max_cost = parseInt(maxC.value, 10) || 60;
        if (ext) entry.extra_points = parseInt(ext.value, 10) || 0;
        catalogPayload[key] = entry;
    });

    const keptTg = [];
    document.querySelectorAll('.tg-chat-existing').forEach(row => {
        keptTg.push({ uid: row.dataset.uid, name: row.querySelector('.tg-chat-name').value.trim() });
    });
    const newTg = [];
    document.querySelectorAll('.tg-chat-new').forEach(row => {
        newTg.push({ name: row.querySelector('.tg-chat-name').value.trim(), chat_id: row.dataset.chatId });
    });

    const payload = {
        active_stops_dataset: activeDs,
        target_stops: parseInt(document.getElementById('target_stops').value, 10) || 12,
        max_history: parseInt(document.getElementById('max_history').value, 10) || 30,
        num_bonus_stops: Math.max(0, parseInt(document.getElementById('num_bonus_stops').value, 10) || 0),
        bonus_stop_extra_points: Math.max(0, parseInt(document.getElementById('bonus_stop_extra_points').value, 10) || 2),
        auto_calculate_stops: document.getElementById('auto_calculate_stops').checked,
        teams_list: teamsList,
        points_stop_reached: parseInt(document.getElementById('points_stop_reached').value, 10) || 2,
        points_caught_team: parseInt(document.getElementById('points_caught_team').value, 10) || 5,
        points_was_caught: parseInt(document.getElementById('points_was_caught').value, 10) || -3,
        start_time: document.getElementById('start_time').value,
        end_time: document.getElementById('end_time').value,
        enable_mid_game_swap: document.getElementById('enable_mid_game_swap').checked,
        shuffle_stops_on_swap: document.getElementById('shuffle_stops_on_swap').checked,
        auto_approve_stops: document.getElementById('auto_approve_stops').checked,
        stop_radius_meters: parseFloat(document.getElementById('stop_radius_meters').value) || 75,
        enable_geofences: document.getElementById('enable_geofences').checked,
        nextbike_cities: selectedNextbikeCities,
        share_admin_location: document.getElementById('share_admin_location').checked,
        logos: {
            header: document.getElementById('logo_slot_header')?.value || '',
            header_dark: document.getElementById('logo_slot_header_dark')?.value || '',
            startpage: document.getElementById('logo_slot_startpage')?.value || '',
            pwa_icon: document.getElementById('logo_slot_pwa_icon')?.value || '',
        },
        branding: {
            organization_name: document.getElementById('branding_org_name')?.value || '',
            contact_name: document.getElementById('branding_contact_name')?.value || '',
            contact_email: document.getElementById('branding_contact_email')?.value || '',
            game_area_hint: document.getElementById('branding_area_hint')?.value || '',
        },
        powerup_shop: {
            enabled: document.getElementById('powerup_shop_enabled').checked,
            token_interval_sec: parseInt(document.getElementById('pu_token_interval_sec').value, 10) || 60,
            start_offset_min: parseInt(document.getElementById('pu_start_offset_min').value, 10) || 0,
            starting_tokens: parseInt(document.getElementById('pu_starting_tokens').value, 10) || 0,
            endgame_lock_min: parseInt(document.getElementById('pu_endgame_lock_min').value, 10) || 5,
            limit_scope: document.getElementById('pu_limit_scope').value,
            halftime_behavior: document.getElementById('pu_halftime_behavior').value,
            catalog: catalogPayload,
        },
        telegram_enabled: document.getElementById('telegram_enabled').checked,
        vapid_email: (document.getElementById('vapid_email')?.value || '').trim(),
        new_telegram_bot_token: (document.getElementById('new_telegram_bot_token')?.value || '').trim(),
        clear_telegram_token: document.getElementById('clear_telegram_token').value === 'true',
        kept_telegram_chats: keptTg,
        new_telegram_chats: newTg,
    };

    const { ok, data } = await apiFetchJson(`/adminconsole-${encodeURIComponent(adminSlug)}/settings`, {
        method: 'POST',
        body: payload,
    });
    if (ok && data?.success) {
        if (data.warning) alert(data.warning);
        showToast('Einstellungen gespeichert!', 'ok');
        setTimeout(() => { window.location.href = apiUrl(`/adminconsole-${data.new_admin_url}`); }, 600);
    } else {
        showToast(data?.error || 'Fehler beim Speichern.', 'err', 6000);
    }
});

// --- GEFAHRENZONE ---
async function dangerPost(endpoint, confirmText, successText, redirectToAdmin = false) {
    if (!confirm(confirmText)) return;
    const { ok, data } = await apiFetchJson(`/adminconsole-${encodeURIComponent(adminSlug)}/${endpoint}`, { method: 'POST' });
    if (ok && data?.success) {
        showToast(successText, 'ok');
        setTimeout(() => {
            if (redirectToAdmin) window.location.href = apiUrl(`/adminconsole-${adminSlug}`);
            else window.location.reload();
        }, 700);
    } else {
        showToast(data?.error || 'Aktion fehlgeschlagen.', 'err');
    }
}

document.getElementById('btn-danger-reset')?.addEventListener('click', () =>
    dangerPost('reset', 'ALLE Spielstände, GPS-Verläufe, Logs, Powerups & Zeiten unwiderruflich löschen?', 'Spiel zurückgesetzt.')
);
document.getElementById('btn-danger-roles')?.addEventListener('click', () =>
    dangerPost('randomize_roles', 'Rollen für alle aktiven Teams zufällig neu auslosen?', 'Rollen neu verteilt.')
);
document.getElementById('btn-danger-stops')?.addEventListener('click', () =>
    dangerPost('shuffle_stops', 'Aktive Haltestellen komplett neu würfeln & Historie leeren?', 'Haltestellen neu gewürfelt.', true)
);
document.getElementById('btn-danger-pins')?.addEventListener('click', () =>
    dangerPost('randomize_pins', 'Neue 4-stellige PINs & URLs für alle Teams generieren?', 'Neue PINs generiert.')
);
