import { apiFetchJson, escapeHtml, formatClock, showToast } from '../core/api.js';

const adminSlug = window.__DEBUG_CONFIG__.adminSlug;
const LOG_CATS = ['traccar_api', 'gps_background_worker', 'requests', 'game_actions', 'server_status', 'nextbike_api', 'web_push', 'powerups'];

let lastUpdateMs = null;
let lastSysInfo = null;
let procSort = 'ram';

// --- CHART.JS ---
const baseChartOpts = {
    responsive: true,
    maintainAspectRatio: false,
    animation: { duration: 0 },
    scales: { x: { display: false }, y: { min: 0, max: 100, grid: { color: 'rgba(255,255,255,0.06)' }, ticks: { display: false } } },
    plugins: { legend: { display: false }, tooltip: { enabled: false } },
};

const cpuChart = new Chart(document.getElementById('cpuChart').getContext('2d'), {
    type: 'line',
    data: { labels: Array(30).fill(''), datasets: [{ data: Array(30).fill(0), borderColor: '#049EAB', backgroundColor: 'rgba(4,158,171,0.22)', fill: true, pointRadius: 0, borderWidth: 2 }] },
    options: baseChartOpts,
});
const ramChart = new Chart(document.getElementById('ramChart').getContext('2d'), {
    type: 'line',
    data: { labels: Array(30).fill(''), datasets: [{ data: Array(30).fill(0), borderColor: '#AEC905', backgroundColor: 'rgba(174,201,5,0.22)', fill: true, pointRadius: 0, borderWidth: 2 }] },
    options: baseChartOpts,
});

function setBadge(id, text, cls) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    el.className = `badge ${cls}`;
}

function renderProcesses() {
    const box = document.getElementById('content-procs');
    if (!box || !lastSysInfo) return;
    const rows = procSort === 'cpu' ? (lastSysInfo.top_processes_cpu || []) : (lastSysInfo.top_processes_ram || []);
    if (!rows.length) { box.textContent = 'Keine Prozessdaten verfügbar.'; return; }
    box.innerHTML = `<table class="vcd-table"><thead><tr><th>PID</th><th>Name</th><th>CPU</th><th>RAM</th></tr></thead><tbody>${rows.map(p => `<tr><td>${p.pid}</td><td>${escapeHtml(p.name)}</td><td>${p.cpu_percent}%</td><td>${p.memory_percent}%</td></tr>`).join('')}</tbody></table>`;
}

document.getElementById('btn-proc-ram')?.addEventListener('click', () => { procSort = 'ram'; renderProcesses(); });
document.getElementById('btn-proc-cpu')?.addEventListener('click', () => { procSort = 'cpu'; renderProcesses(); });

function renderNextbikeDiag(nb) {
    if (!nb) return;
    setBadge('nb-status', nb.enabled ? `AKTIV (${nb.configured_cities_count} Städte)` : 'INAKTIV', nb.enabled ? 'badge-ok' : 'badge-keine');
    const cc = nb.cities_cache || {};
    document.getElementById('nb-cities-cache').textContent = cc.loaded ? `${cc.count} Städte (Alter: ${cc.age_sec}s / ${cc.ttl_sec}s)` : 'Nicht im Cache';
    const m = nb.metrics || {};
    document.getElementById('nb-metrics').textContent = `Live-Fetches: ${m.live_fetches || 0} · Cache-Hits: ${m.live_cache_hits || 0} · Fehler: ${(m.live_errors || 0) + (m.cities_errors || 0)} · Latenz: ${m.live_last_latency_ms ?? m.cities_last_latency_ms ?? '-'} ms`;
    const errEl = document.getElementById('nb-last-error');
    const lastErr = m.live_last_error || m.cities_last_error;
    errEl.textContent = lastErr || 'Keine Fehler';
    errEl.style.color = lastErr ? '#F87171' : '#86EFAC';

    const tbl = document.getElementById('nb-live-table');
    if (!nb.live_cities?.length) {
        tbl.innerHTML = '<div style="color:#94A3B8;font-size:0.84rem;">Keine Nextbike-Städte in den Einstellungen ausgewählt.</div>';
    } else {
        tbl.innerHTML = `<table class="vcd-table"><thead><tr><th>Stadt</th><th>Cache</th><th>Stationen</th><th>Räder</th><th>Latenz</th></tr></thead><tbody>${nb.live_cities.map(c => `
            <tr>
                <td><b>${escapeHtml(c.name)}</b> <span class="debug-code">${c.uid}</span></td>
                <td>${c.cached ? `${c.age_sec}s / ${c.ttl_sec}s` : 'Leer'}</td>
                <td>${c.stations_count} (+${c.free_bikes_count} frei)</td>
                <td><b>${c.available_bikes_sum}</b></td>
                <td>${c.last_latency_ms != null ? `${c.last_latency_ms} ms` : '-'}</td>
            </tr>
        `).join('')}</tbody></table>`;
    }
}

function renderPushAndTelegram(push, tg) {
    if (push) {
        setBadge('push-vapid-badge', push.vapid_ready && push.subject_valid ? 'BEREIT' : 'PRÜFEN', push.vapid_ready && push.subject_valid ? 'badge-ok' : 'badge-danger');
        document.getElementById('push-subject').textContent = push.vapid_subject || '-';
        document.getElementById('push-subs').textContent = `${push.subscriptions_total} gesamt (${push.subscriptions_teams} Teams, ${push.subscriptions_admin} Admin)`;
        document.getElementById('push-stats').textContent = `Gesendet: ${push.sent} · Fehler: ${push.failed} · Abgelaufen bereinigt: ${push.expired_removed}`;
        document.getElementById('push-last-err').textContent = push.last_error || 'Keine Fehler';
    }
    if (tg) {
        setBadge('tg-status-badge', tg.enabled && tg.token_configured ? 'AKTIV' : 'INAKTIV', tg.enabled && tg.token_configured ? 'badge-ok' : 'badge-keine');
        document.getElementById('tg-info').textContent = `Token: ${tg.token_configured ? 'Gesetzt' : 'Fehlt'} · Empfänger: ${tg.recipient_count} · Gesendet: ${tg.sent} · Fehler: ${tg.failed}`;
        document.getElementById('tg-last-err').textContent = tg.last_error || 'Keine Fehler';
    }
}

function renderPowerupsAndWorkers(pu, workers) {
    if (pu) {
        setBadge('pu-shop-badge', pu.enabled ? 'AKTIV' : 'DEAKTIVIERT', pu.enabled ? 'badge-ok' : 'badge-keine');
        document.getElementById('pu-counts').textContent = `Käufe: ${pu.total_purchases} · Aktiv: ${pu.active_count} · Rückgängig: ${pu.undone_purchases}`;
        const list = document.getElementById('pu-active-list');
        list.innerHTML = pu.active_powerups?.length
            ? pu.active_powerups.map(p => `<div class="debug-kv-row"><span><b>${escapeHtml(p.name)}</b> (${escapeHtml(p.buyer)})</span><span class="debug-code">${p.expires_at ? 'bis ' + formatClock(p.expires_at) : 'offen'}</span></div>`).join('')
            : '<div style="color:#94A3B8;font-size:0.84rem;">Keine aktiven Powerups.</div>';
    }
    const wBox = document.getElementById('workers-list');
    if (wBox) {
        wBox.innerHTML = workers?.length
            ? workers.map(w => `
                <div class="debug-kv-row">
                    <div><b>${escapeHtml(w.name)}</b><div style="font-size:0.76rem;color:#94A3B8;">Läufe: ${w.runs} · Dauer: ${w.last_duration_ms ?? '-'} ms · ${escapeHtml(w.note || w.last_error || '')}</div></div>
                    <span class="badge ${w.status === 'healthy' ? 'badge-ok' : 'badge-danger'}">${escapeHtml(w.status)}</span>
                </div>
            `).join('')
            : '<div style="color:#94A3B8;font-size:0.84rem;">Noch keine Heartbeats.</div>';
    }
}

async function loadStatus() {
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/status`);
    if (!ok || !data) return;

    setBadge('st-api', data.api_online ? 'ONLINE' : (data.api_error || 'OFFLINE'), data.api_online ? 'badge-ok' : 'badge-danger');
    setBadge('st-osmand', data.osmand_port_open ? 'OFFEN (5055)' : 'GESCHLOSSEN', data.osmand_port_open ? 'badge-ok' : 'badge-danger');
    document.getElementById('st-user').textContent = data.traccar_user || '-';
    document.getElementById('st-dev-count').textContent = String((data.devices || []).length);

    setBadge('st-proc', data.process_running ? `LÄUFT (PID ${data.process_pid})` : 'GESTOPPT', data.process_running ? 'badge-ok' : 'badge-danger');
    setBadge('st-java', data.java_installed ? 'OK' : 'FEHLT', data.java_installed ? 'badge-ok' : 'badge-danger');
    setBadge('st-jar', data.jar_exists ? 'OK' : 'FEHLT', data.jar_exists ? 'badge-ok' : 'badge-danger');
    setBadge('st-xml', data.xml_exists ? 'OK' : 'FEHLT', data.xml_exists ? 'badge-ok' : 'badge-danger');
    setBadge('st-db', data.db_exists ? 'ANGELEGT' : 'LEER', data.db_exists ? 'badge-ok' : 'badge-catcher');

    setBadge('st-gamedb', `${data.game_db_size_kb} KB`, 'badge-ok');
    document.getElementById('st-phase').textContent = (data.game_phase || '-').toUpperCase();
    document.getElementById('st-teams').textContent = `${data.num_teams} Teams · ${data.stops_loaded_count} Hst. (${data.active_dataset || '-'})`;
    document.getElementById('st-records').textContent = `Score-Ledger: ${data.score_events_count} · GPS-Punkte: ${data.location_history_count} · Logos: ${data.logos_count}`;
    document.getElementById('st-threads').textContent = `${data.active_threads} Threads · Python ${data.python_version}`;

    renderNextbikeDiag(data.nextbike);
    renderPushAndTelegram(data.web_push, data.telegram);
    renderPowerupsAndWorkers(data.powerups, data.workers);

    if (data.sys_info) {
        lastSysInfo = data.sys_info;
        document.getElementById('st-node').textContent = `${data.sys_info.node} (${data.sys_info.os})`;
        setBadge('st-cpu', `${data.sys_info.cpu_percent}% (${data.sys_info.cpu_cores} Cores)`, data.sys_info.cpu_percent > 85 ? 'badge-danger' : 'badge-ok');
        setBadge('st-ram', `${data.sys_info.ram_percent}% (${data.sys_info.ram_used_gb}/${data.sys_info.ram_total_gb} GB)`, data.sys_info.ram_percent > 85 ? 'badge-catcher' : 'badge-ok');
        setBadge('st-disk', `${data.sys_info.disk_percent}% (${data.sys_info.disk_total_gb} GB)`, data.sys_info.disk_percent > 90 ? 'badge-danger' : 'badge-ok');
        document.getElementById('st-wlan').textContent = data.sys_info.wifi_signal ? `${data.sys_info.wifi_ssid} (${data.sys_info.wifi_signal})` : data.sys_info.wifi_ssid;

        cpuChart.data.datasets[0].data.shift(); cpuChart.data.datasets[0].data.push(data.sys_info.cpu_percent); cpuChart.update();
        ramChart.data.datasets[0].data.shift(); ramChart.data.datasets[0].data.push(data.sys_info.ram_percent); ramChart.update();
        document.getElementById('chart-cpu-val').textContent = `${data.sys_info.cpu_percent}%`;
        document.getElementById('chart-ram-val').textContent = `${data.sys_info.ram_percent}%`;

        document.getElementById('content-net').innerHTML = `App: 📤 ${data.sys_info.net_io.app_sent_mb} MB / 📥 ${data.sys_info.net_io.app_recv_mb} MB<br>Server: 📤 ${data.sys_info.net_io.sys_sent_mb} MB / 📥 ${data.sys_info.net_io.sys_recv_mb} MB`;
        const temps = [...(data.sys_info.temperatures || []).map(t => `${escapeHtml(t.label)}: <b>${t.current}°C</b>`), ...(data.sys_info.fans || []).map(f => `Lüfter ${escapeHtml(f.label)}: <b>${f.current} RPM</b>`)];
        document.getElementById('content-temps').innerHTML = temps.length ? temps.join('<br>') : 'Keine Sensoren verfügbar.';
        renderProcesses();
    }

    // Geräte & Webhooks
    const devBox = document.getElementById('devices-container');
    devBox.innerHTML = data.devices?.length
        ? `<table class="vcd-table"><thead><tr><th>ID</th><th>Name</th><th>Slug</th><th>Status</th></tr></thead><tbody>${data.devices.map(d => `<tr><td>${d.id}</td><td><b>${escapeHtml(d.name)}</b></td><td><span class="debug-code">${escapeHtml(d.uniqueId)}</span></td><td><span class="badge ${d.status === 'online' ? 'badge-ok' : 'badge-catcher'}">${escapeHtml(d.status || 'unknown')}</span></td></tr>`).join('')}</tbody></table>`
        : '<div style="color:#94A3B8;font-size:0.85rem;">Keine Geräte registriert.</div>';

    const whBox = document.getElementById('webhooks-container');
    whBox.innerHTML = data.recent_webhooks?.length
        ? `<table class="vcd-table"><thead><tr><th>Zeit</th><th>Slug</th><th>Koordinaten</th><th>Status</th></tr></thead><tbody>${data.recent_webhooks.map(w => `<tr><td>${escapeHtml(w.time_str)}</td><td><span class="debug-code">${escapeHtml(w.identifier)}</span></td><td>${w.lat != null ? Number(w.lat).toFixed(5) : '-'}, ${w.lon != null ? Number(w.lon).toFixed(5) : '-'}</td><td><span class="badge ${w.matched ? 'badge-ok' : 'badge-catcher'}">${escapeHtml(w.status)}</span></td></tr>`).join('')}</tbody></table>`
        : '<div style="color:#94A3B8;font-size:0.85rem;">Noch keine GPS-Pakete empfangen.</div>';

    // Log Counts aktualisieren
    if (data.log_counts) {
        LOG_CATS.forEach(c => {
            const cnt = document.getElementById(`log-cnt-${c}`);
            if (cnt) cnt.textContent = `(${data.log_counts[c] || 0})`;
        });
    }

    lastUpdateMs = Date.now();
}

setInterval(() => {
    const el = document.getElementById('st-last-update');
    if (el && lastUpdateMs) {
        const s = Math.max(0, Math.floor((Date.now() - lastUpdateMs) / 1000));
        el.textContent = `Update vor ${s}s`;
    }
}, 1000);

// --- ACTIONS ---
document.getElementById('btn-refresh-now')?.addEventListener('click', loadStatus);

document.getElementById('btn-force-sync')?.addEventListener('click', async () => {
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/sync`, { method: 'POST' });
    showToast(ok && data?.success ? 'Traccar synchronisiert!' : `Fehler: ${data?.error || ''}`, ok && data?.success ? 'ok' : 'err');
    loadStatus();
});

document.getElementById('btn-hard-reset')?.addEventListener('click', async () => {
    if (!confirm('Traccar-Server und H2-DB komplett zurücksetzen?')) return;
    showToast('Traccar wird zurückgesetzt (ca. 10–15s)...', 'warn', 8000);
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/hard_reset`, { method: 'POST' });
    showToast(ok && data?.success ? 'Traccar frisch initialisiert!' : (data?.error || 'Reset läuft noch.'), ok && data?.success ? 'ok' : 'warn');
    loadStatus();
});

document.getElementById('btn-restart-services')?.addEventListener('click', async () => {
    if (!confirm('Flask & Traccar jetzt neustarten?')) return;
    await apiFetchJson(`/adminconsole-${encodeURIComponent(adminSlug)}/api/restart_flask`, { method: 'POST' });
    showToast('Neustart ausgelöst. Lade in 5s neu...', 'warn', 5000);
    setTimeout(() => location.reload(), 5000);
});

document.getElementById('btn-run-update')?.addEventListener('click', async () => {
    if (!confirm('update.py jetzt ausführen?')) return;
    const outBox = document.getElementById('update-console-container');
    const pre = document.getElementById('update-console-output');
    outBox.style.display = 'block';
    pre.textContent = 'Starte update.py...';
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/run_update`, { method: 'POST' });
    pre.textContent = data?.output || data?.error || 'Fertig.';
    pre.style.color = ok && data?.returncode === 0 ? '#86EFAC' : '#F87171';
});

document.getElementById('btn-test-nextbike')?.addEventListener('click', async () => {
    showToast('Teste Nextbike Live-API...', 'info', 2500);
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/test_nextbike`, { method: 'POST' });
    if (ok && data?.success) {
        renderNextbikeDiag(data.nextbike);
        showToast(`Nextbike OK: ${data.cities_total} Städte, ${data.live_places_total} Live-Orte (${data.latency_ms} ms).`, 'ok', 5000);
    } else {
        showToast('Nextbike API Test fehlgeschlagen.', 'err');
    }
});

document.getElementById('btn-clear-nextbike-cache')?.addEventListener('click', async () => {
    await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/clear_nextbike_cache`, { method: 'POST' });
    showToast('Nextbike-Caches geleert.', 'ok');
    loadStatus();
});

// --- LOG SETTINGS ---
async function loadLogSettings() {
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/log_settings`);
    if (!ok || !data?.settings) return;
    LOG_CATS.forEach(c => {
        const cb = document.getElementById(`log-cb-${c}`);
        if (cb) cb.checked = Boolean(data.settings[c]);
    });
}

LOG_CATS.forEach(cat => {
    document.getElementById(`log-cb-${cat}`)?.addEventListener('change', async e => {
        await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/log_settings`, {
            method: 'POST',
            body: { category: cat, enabled: e.target.checked },
        });
        showToast(`Log "${cat}" ${e.target.checked ? 'aktiviert' : 'deaktiviert'}.`, 'info', 1800);
    });
});

document.getElementById('btn-clear-log')?.addEventListener('click', async () => {
    if (!confirm('Debug-Log (log.json) wirklich leeren?')) return;
    await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/clear_log`, { method: 'POST' });
    showToast('Debug-Log geleert.', 'ok');
    loadStatus();
});

// --- URL / SUBPATH CONFIG ---
function toggleUrlInputs() {
    document.getElementById('cfg-base-manual-wrap').style.display = document.getElementById('cfg-base-mode').value === 'manual' ? 'block' : 'none';
    document.getElementById('cfg-pos-manual-wrap').style.display = document.getElementById('cfg-pos-mode').value === 'manual' ? 'block' : 'none';
}
document.getElementById('cfg-base-mode')?.addEventListener('change', toggleUrlInputs);
document.getElementById('cfg-pos-mode')?.addEventListener('change', toggleUrlInputs);

function applyUrlData(data) {
    if (!data?.success) return;
    document.getElementById('cfg-base-mode').value = data.config.base_path_mode || 'auto';
    document.getElementById('cfg-base-path').value = data.config.base_path || '/';
    document.getElementById('cfg-pos-mode').value = data.config.position_mode || 'auto';
    document.getElementById('cfg-pos-target').value = data.config.position_target || '/position';
    document.getElementById('url-det-hdr').textContent = data.detected.forwarded_prefix || '(kein Header → Root)';
    document.getElementById('url-det-base').textContent = data.detected.public_base_url || '-';
    document.getElementById('url-det-pos').textContent = data.detected.traccar_position_url || '-';
    toggleUrlInputs();
}

async function loadUrlConfig() {
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/url_config`);
    if (ok) applyUrlData(data);
}

document.getElementById('btn-save-url-cfg')?.addEventListener('click', async () => {
    const { ok, data } = await apiFetchJson(`/api/traccar_debug/${encodeURIComponent(adminSlug)}/url_config`, {
        method: 'POST',
        body: {
            base_path_mode: document.getElementById('cfg-base-mode').value,
            base_path: document.getElementById('cfg-base-path').value.trim(),
            position_mode: document.getElementById('cfg-pos-mode').value,
            position_target: document.getElementById('cfg-pos-target').value.trim(),
        },
    });
    if (ok && data?.success) { applyUrlData(data); showToast('URL-Pfade gespeichert!', 'ok'); }
    else showToast(data?.error || 'Fehler.', 'err');
});

loadUrlConfig();
loadLogSettings();
loadStatus();
setInterval(loadStatus, 5000);
