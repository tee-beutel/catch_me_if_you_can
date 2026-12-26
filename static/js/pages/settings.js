/**
 * Settings Page Controller: Category tabs, dirty-tracking sticky save bar, Teams CRUD, Nextbike search, Logos upload & slot picker, Telegram masked recipients, Danger Zone.
 */
import { apiJson, escapeHtml, showToast, url } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';

const adminSlug = window.SETTINGS_CTX.adminSlug;
let dirty = false;

function markDirty() {
    dirty = true;
    const badge = document.getElementById('settings-dirty-badge');
    if (badge) badge.style.display = 'inline-block';
}

function clearDirty() {
    dirty = false;
    const badge = document.getElementById('settings-dirty-badge');
    if (badge) badge.style.display = 'none';
}

function initTabs() {
    const btns = document.querySelectorAll('.settings-tabs .vcd-tab-btn');
    const panels = document.querySelectorAll('.settings-panels .vcd-tab-panel');
    btns.forEach((btn) => {
        btn.addEventListener('click', () => {
            const tab = btn.dataset.tab;
            btns.forEach((b) => b.classList.toggle('is-active', b === btn));
            panels.forEach((p) => p.classList.toggle('is-active', p.dataset.tab === tab));
        });
    });
}

function collectAllSettings() {
    const val = (id) => document.getElementById(id)?.value ?? '';
    const num = (id, def = 0) => {
        const v = parseFloat(val(id));
        return Number.isNaN(v) ? def : v;
    };
    const intVal = (id, def = 0) => {
        const v = parseInt(val(id), 10);
        return Number.isNaN(v) ? def : v;
    };
    const chk = (id) => Boolean(document.getElementById(id)?.checked);

    const game_config = {
        start_time: val('cfg-start-time'),
        end_time: val('cfg-end-time'),
        timezone: val('cfg-timezone') || 'Europe/Berlin',
        active_dataset: val('cfg-active-dataset'),
        base_stop_points: num('cfg-base-stop-points', 10),
        catch_hunter_points: num('cfg-catch-hunter-points', 15),
        catch_prey_penalty: num('cfg-catch-prey-penalty', -10),
        stop_radius_meters: num('cfg-stop-radius', 100),
        num_bonus_stops: intVal('cfg-num-bonus', 1),
        bonus_stop_points: num('cfg-bonus-points', 2),
        halftime_swap: chk('cfg-halftime-swap'),
        halftime_reroll_stops: chk('cfg-halftime-reroll'),
        auto_target_stops: chk('cfg-auto-target'),
        target_stops: intVal('cfg-target-stops', 3),
        auto_max_history: chk('cfg-auto-history'),
        max_history: intVal('cfg-max-history', 12),
        share_admin_location: chk('cfg-share-admin-loc'),
    };

    const items = {};
    document.querySelectorAll('[data-pu-key]').forEach((card) => {
        const k = card.dataset.puKey;
        const item = {};
        card.querySelectorAll('[data-pu-field]').forEach((inp) => {
            const f = inp.dataset.puField;
            if (inp.type === 'checkbox') item[f] = inp.checked;
            else if (inp.type === 'number') item[f] = parseFloat(inp.value || '0');
            else item[f] = inp.value;
        });
        items[k] = item;
    });

    const powerup_config = {
        enabled: chk('pu-global-enabled'),
        token_interval_sec: intVal('pu-token-interval', 60),
        start_offset_min: intVal('pu-start-offset', 0),
        starting_tokens: intVal('pu-starting-tokens', 5),
        halftime_behavior: val('pu-halftime-behavior') || 'freeze',
        limit_scope: val('pu-limit-scope') || 'per_phase',
        endgame_lock_min: intVal('pu-endgame-lock', 5),
        items,
    };

    const branding_config = {
        organization_name: val('brand-org-name'),
        contact_name: val('brand-contact-name'),
        contact_email: val('brand-contact-email'),
        logo_header: val('brand-logo-header'),
        logo_hero: val('brand-logo-hero'),
        logo_dark: val('brand-logo-dark'),
        logo_app_icon: val('brand-logo-app-icon'),
    };

    const selectedCities = [];
    document.querySelectorAll('#nb-selected-list [data-city-uid]').forEach((el) => {
        selectedCities.push({ uid: el.dataset.cityUid, name: el.dataset.cityName });
    });

    const notification_config = {
        nextbike_cities: selectedCities,
        telegram_enabled: chk('tg-enabled'),
        telegram_bot_token: val('tg-bot-token'),
        vapid_subject: val('brand-contact-email'),
    };

    return { game_config, powerup_config, branding_config, notification_config };
}

async function saveAllSettings() {
    try {
        const res = await apiJson(`/api/admin/${adminSlug}/settings`, {
            method: 'POST',
            body: JSON.stringify(collectAllSettings()),
        });
        clearDirty();
        showToast('Alle Einstellungen gespeichert!');
        if (res.sizing) {
            const box = document.getElementById('sizing-summary');
            if (box) {
                box.textContent = `Empfehlung: ${res.sizing.target_stops} aktive Haltestellen, ${res.sizing.max_history} Historie (${res.sizing.utilization_pct}% Auslastung)`;
            }
        }
    } catch (err) { showToast(err.message, true); }
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions('settings');
    initTabs();

    document.querySelectorAll('input, select, textarea').forEach((el) => {
        el.addEventListener('change', markDirty);
    });

    document.getElementById('btn-save-settings')?.addEventListener('click', saveAllSettings);

    // Logo slot visual pickers
    document.querySelectorAll('.logo-option').forEach((opt) => {
        opt.addEventListener('click', () => {
            const slot = opt.dataset.slot;
            const path = opt.dataset.path;
            document.getElementById(`brand-${slot}`).value = path;
            document.querySelectorAll(`.logo-option[data-slot="${slot}"]`).forEach((o) => o.classList.toggle('is-selected', o === opt));
            markDirty();
        });
    });

    // Logo upload
    document.getElementById('btn-upload-logo')?.addEventListener('click', async () => {
        const fileIn = document.getElementById('logo-upload-input');
        if (!fileIn.files.length) return showToast('Bitte eine Bilddatei wählen.', true);
        const fd = new FormData();
        fd.append('file', fileIn.files[0]);
        try {
            const resp = await fetch(url(`/api/admin/${adminSlug}/logos`), { method: 'POST', body: fd });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.error || 'Upload fehlgeschlagen');
            showToast('Logo hochgeladen! Seite wird aktualisiert...');
            setTimeout(() => window.location.reload(), 600);
        } catch (err) { showToast(err.message, true); }
    });

    // Nextbike city search
    document.getElementById('btn-nb-search')?.addEventListener('click', async () => {
        const q = document.getElementById('nb-search-input').value.trim();
        try {
            const res = await apiJson(`/api/nextbike/cities?q=${encodeURIComponent(q)}`);
            const box = document.getElementById('nb-search-results');
            box.innerHTML = res.cities.map((c) => `
                <div style="display:flex;justify-content:space-between;align-items:center;padding:6px;border-bottom:1px solid var(--vcd-border);">
                    <div><strong>${escapeHtml(c.name)}</strong> (${escapeHtml(c.country)}) ${c.distance_km !== null ? `— ${c.distance_km} km` : ''} ${c.distance_warning ? '<span class="vcd-badge vcd-badge--danger">&gt;250 km!</span>' : ''}</div>
                    <button type="button" class="vcd-btn vcd-btn--sm vcd-btn--green" data-add-city="${escapeHtml(c.uid)}" data-city-name="${escapeHtml(c.name)}">Auswählen</button>
                </div>`).join('') || '<p>Keine Städte gefunden.</p>';
            box.querySelectorAll('[data-add-city]').forEach((b) => {
                b.addEventListener('click', () => {
                    const list = document.getElementById('nb-selected-list');
                    if (list.querySelector(`[data-city-uid="${b.dataset.addCity}"]`)) return;
                    const div = document.createElement('div');
                    div.dataset.cityUid = b.dataset.addCity;
                    div.dataset.cityName = b.dataset.cityName;
                    div.style = 'display:flex;justify-content:space-between;padding:4px 8px;border:1px solid var(--vcd-border);margin-bottom:4px;';
                    div.innerHTML = `<span>${escapeHtml(b.dataset.cityName)} (${escapeHtml(b.dataset.addCity)})</span><button type="button" class="vcd-btn vcd-btn--sm vcd-btn--danger">Entfernen</button>`;
                    div.querySelector('button').addEventListener('click', () => { div.remove(); markDirty(); });
                    list.appendChild(div);
                    markDirty();
                });
            });
        } catch (err) { showToast(err.message, true); }
    });

    document.querySelectorAll('#nb-selected-list button').forEach((btn) => {
        btn.addEventListener('click', () => { btn.parentElement.remove(); markDirty(); });
    });

    // Teams CRUD
    document.getElementById('form-add-team')?.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        try {
            await apiJson(`/api/admin/${adminSlug}/teams`, {
                method: 'POST',
                body: JSON.stringify({
                    display_name: document.getElementById('new-team-name').value.trim(),
                    pin: document.getElementById('new-team-pin').value.trim(),
                    role: document.getElementById('new-team-role').value,
                }),
            });
            showToast('Team angelegt!');
            window.location.reload();
        } catch (err) { showToast(err.message, true); }
    });

    document.querySelectorAll('[data-team-role-sel]').forEach((sel) => {
        sel.addEventListener('change', async () => {
            try {
                await apiJson(`/api/admin/${adminSlug}/teams/${sel.dataset.teamRoleSel}`, {
                    method: 'PATCH',
                    body: JSON.stringify({ role: sel.value }),
                });
                showToast('Rolle aktualisiert.');
            } catch (err) { showToast(err.message, true); }
        });
    });

    document.querySelectorAll('[data-team-del]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            if (!confirm('Team wirklich löschen?')) return;
            try {
                await apiJson(`/api/admin/${adminSlug}/teams/${btn.dataset.teamDel}`, { method: 'DELETE' });
                window.location.reload();
            } catch (err) { showToast(err.message, true); }
        });
    });

    // Telegram recipients
    document.getElementById('btn-tg-add')?.addEventListener('click', async () => {
        const name = document.getElementById('tg-rec-name').value.trim();
        const chat_id = document.getElementById('tg-rec-chatid').value.trim();
        try {
            await apiJson(`/api/admin/${adminSlug}/telegram/recipients`, {
                method: 'POST',
                body: JSON.stringify({ name, chat_id }),
            });
            window.location.reload();
        } catch (err) { showToast(err.message, true); }
    });

    document.querySelectorAll('[data-tg-del]').forEach((btn) => {
        btn.addEventListener('click', async () => {
            try {
                await apiJson(`/api/admin/${adminSlug}/telegram/recipients`, {
                    method: 'DELETE',
                    body: JSON.stringify({ uid: btn.dataset.tgDel }),
                });
                window.location.reload();
            } catch (err) { showToast(err.message, true); }
        });
    });

    // Danger zone
    document.getElementById('btn-reset-game')?.addEventListener('click', async () => {
        if (!confirm('Wirklich alle laufenden Spieldaten zurücksetzen?')) return;
        try {
            await apiJson(`/api/admin/${adminSlug}/reset_game`, { method: 'POST', body: JSON.stringify({ keep_teams_and_settings: true }) });
            showToast('Spiel zurückgesetzt.');
        } catch (err) { showToast(err.message, true); }
    });
});
