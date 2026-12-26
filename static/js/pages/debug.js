/**
 * Debug & Subsystem Monitor Page: Chart.js CPU/RAM graphs, Traccar, Nextbike, Push, Powerups, Telegram, Workers, Routing, Logs, Update.
 */
import { apiJson, escapeHtml, formatTime, showToast, url } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';

const adminSlug = window.DEBUG_CTX.adminSlug;
let sysChart = null;
let procSort = 'cpu';

function renderChart(history) {
    const canvas = document.getElementById('debug-sys-chart');
    if (!canvas || typeof Chart === 'undefined') return;
    const labels = history.map((h) => formatTime(h.ts));
    const cpu = history.map((h) => h.cpu_percent);
    const ram = history.map((h) => h.ram_percent);
    if (!sysChart) {
        sysChart = new Chart(canvas, {
            type: 'line',
            data: {
                labels,
                datasets: [
                    { label: 'CPU %', data: cpu, borderColor: '#049EAB', tension: 0.2 },
                    { label: 'RAM %', data: ram, borderColor: '#AEC905', tension: 0.2 },
                ],
            },
            options: {
                animation: false,
                scales: { y: { min: 0, max: 100 } },
                plugins: { legend: { labels: { color: '#E3EEF2' } } },
            },
        });
    } else {
        sysChart.data.labels = labels;
        sysChart.data.datasets[0].data = cpu;
        sysChart.data.datasets[1].data = ram;
        sysChart.update();
    }
}

async function refreshDebug() {
    try {
        const d = await apiJson(`/api/debug/${adminSlug}/status?sort=${procSort}`);

        // KPIs
        const tr = d.traccar;
        document.getElementById('kpi-traccar').innerHTML = `<strong>Traccar v5.12</strong><br>
            PID: ${tr.pid ?? '—'} | API 8082: ${tr.api_port_8082 ? 'OK' : 'OFF'} | OsmAnd 5055: ${tr.osmand_port_5055 ? 'OK' : 'OFF'}<br>
            Geräte: ${tr.synced_devices.length} | JRE: ${tr.jre_available ? 'OK' : 'FEHLT'}`;

        const nb = d.nextbike;
        document.getElementById('kpi-nextbike').innerHTML = `<strong>Nextbike Monitor</strong><br>
            Städte-Cache: ${nb.cities_cache.count} Städte (Alter: ${nb.cities_cache.age_sec ?? '—'}s)<br>
            Konfiguriert: ${nb.configured_cities.length} Stadt/Städte`;

        const ps = d.push;
        document.getElementById('kpi-push').innerHTML = `<strong>Web-Push / VAPID</strong><br>
            Quelle: ${escapeHtml(ps.vapid_source)} | Abos: ${ps.total_subscriptions} (Admin: ${ps.admin_subscriptions})<br>
            Gesendet: ${ps.sent} | Fehler: ${ps.failed} | 404/410: ${ps.cleaned_404_410}`;

        const tg = d.telegram;
        document.getElementById('kpi-telegram').innerHTML = `<strong>Telegram</strong><br>
            Aktiv: ${tg.enabled ? 'Ja' : 'Nein'} | Token: <code>${escapeHtml(tg.token_masked || '—')}</code><br>
            Empfänger: ${tg.recipient_count} | Gesendet: ${tg.status.sent_count}`;

        // Traccar Webhooks
        document.getElementById('dbg-webhooks').innerHTML = (d.webhooks || []).slice(0, 15).map((w, i) => `
            <details class="vcd-accordion" data-acc-key="wh_${i}">
                <summary><span>${formatTime(w.ts)} — Webhook</span><span class="vcd-accordion-meta">Payload</span></summary>
                <div class="vcd-accordion-body"><pre class="debug-pre">${escapeHtml(JSON.stringify(w, null, 2))}</pre></div>
            </details>`).join('') || '<p>Noch keine Webhooks empfangen.</p>';
        initAccordions('debug', document.getElementById('dbg-webhooks'));

        // Nextbike Live Details
        document.getElementById('dbg-nextbike-details').innerHTML = nb.configured_cities.map((c) => `
            <tr><td>${escapeHtml(c.name)} (${escapeHtml(c.uid)})</td><td>${c.age_sec ?? '—'}s / ${c.ttl_sec}s</td><td>${c.stations_count}</td><td>${c.free_bikes_count}</td><td>${c.latency_ms ?? '—'} ms</td><td>${escapeHtml(c.last_error?.message || 'OK')}</td></tr>
        `).join('') || '<tr><td colspan="6">Keine Nextbike-Städte konfiguriert.</td></tr>';

        // Push warning
        document.getElementById('dbg-push-warning').textContent = ps.subject_valid ? `Subject OK: ${ps.subject}` : `Warnung: ${ps.subject_warning}`;

        // Powerups inspector
        document.getElementById('dbg-powerups-body').innerHTML = (d.powerups.active_items || []).map((p) => `
            <tr><td>#${p.id}</td><td>${escapeHtml(p.name)}</td><td>${escapeHtml(p.buyer)}</td><td>${escapeHtml(p.target || '—')}</td><td>${p.remaining_sec ?? '—'}s</td><td>${p.unacknowledged ? 'Unquittiert' : 'Aktiv'}</td>
            <td><button class="vcd-btn vcd-btn--sm vcd-btn--danger" data-expire-pu="${p.id}">Ablaufen lassen</button></td></tr>
        `).join('') || '<tr><td colspan="7">Keine aktiven Powerups.</td></tr>';
        document.querySelectorAll('[data-expire-pu]').forEach((btn) => {
            btn.addEventListener('click', async () => {
                await apiJson(`/api/debug/${adminSlug}/powerups/expire/${btn.dataset.expirePu}`, { method: 'POST', body: '{}' });
                showToast('Powerup beendet.');
                refreshDebug();
            });
        });

        // Workers & Caches
        document.getElementById('dbg-workers-body').innerHTML = (d.system.workers || []).map((w) => `
            <tr><td>${escapeHtml(w.name)}</td><td>${w.age_sec ?? '—'}s</td><td>${w.run_count}</td><td>${w.last_duration_ms} ms</td><td>${w.error_count}</td></tr>
        `).join('');
        document.getElementById('dbg-caches-info').textContent = `SQLite: ${d.system.db.size_kb} KB (${d.system.db.journal_mode}) | Datensatz: ${d.dataset.active_dataset} (${d.dataset.stops_count} Stops, ${d.dataset.outer_points} Outer-Pkt, ${d.dataset.exclusion_zones} Sperrzonen) | GTFS: ${d.gtfs.count} Stops (Alter: ${d.gtfs.age_sec ?? '—'}s)`;

        // Hardware, Traffic, Processes
        renderChart(d.system.history || []);
        const trf = d.system.app_traffic;
        document.getElementById('dbg-traffic-info').textContent = `Requests: ${trf.total_requests} | In: ${trf.bytes_in} B | Out: ${trf.bytes_out} B | Uptime: ${trf.uptime_sec}s`;
        document.getElementById('dbg-procs-body').innerHTML = (d.system.top_processes || []).map((p) => `
            <tr><td>${p.pid}</td><td>${escapeHtml(p.name)}</td><td>${p.cpu_percent}%</td><td>${p.memory_percent}%</td></tr>
        `).join('');

        // Proxy headers & logs
        document.getElementById('dbg-proxy-pre').textContent = JSON.stringify(d.proxy_headers, null, 2);
        document.getElementById('dbg-logs-pre').textContent = JSON.stringify(d.logs, null, 2);
    } catch (_) {}
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions('debug');
    refreshDebug();
    setInterval(refreshDebug, 5000);

    document.getElementById('btn-dbg-traccar-sync')?.addEventListener('click', async () => {
        const res = await apiJson(`/api/debug/${adminSlug}/traccar/sync`, { method: 'POST', body: '{}' });
        showToast(res.ok ? `Sync OK (${res.count} Geräte)` : (res.reason || 'Sync Fehler'), !res.ok);
        refreshDebug();
    });
    document.getElementById('btn-dbg-traccar-reset')?.addEventListener('click', async () => {
        if (!confirm('Traccar H2-Datenbank wirklich hart zurücksetzen?')) return;
        await apiJson(`/api/debug/${adminSlug}/traccar/hard_reset`, { method: 'POST', body: '{}' });
        showToast('Traccar Hard-Reset durchgeführt.');
        refreshDebug();
    });
    document.getElementById('btn-dbg-nb-refresh')?.addEventListener('click', async () => {
        await apiJson(`/api/debug/${adminSlug}/nextbike/refresh`, { method: 'POST', body: '{}' });
        showToast('Nextbike-Cache aktualisiert.');
        refreshDebug();
    });
    document.getElementById('btn-dbg-push-test')?.addEventListener('click', async () => {
        const res = await apiJson(`/api/debug/${adminSlug}/push/test`, { method: 'POST', body: '{}' });
        showToast(res.ok ? 'Admin-Test-Push gesendet!' : (res.message || 'Kein Abo.'), !res.ok);
    });
    document.getElementById('btn-dbg-tg-test')?.addEventListener('click', async () => {
        const res = await apiJson(`/api/debug/${adminSlug}/telegram/test`, { method: 'POST', body: '{}' });
        showToast(res.ok ? 'Telegram-Test gesendet!' : (res.reason || res.error || 'Fehler'), !res.ok);
    });
    document.getElementById('btn-dbg-sort-cpu')?.addEventListener('click', () => { procSort = 'cpu'; refreshDebug(); });
    document.getElementById('btn-dbg-sort-ram')?.addEventListener('click', () => { procSort = 'ram'; refreshDebug(); });
    document.getElementById('btn-dbg-routing-save')?.addEventListener('click', async () => {
        await apiJson(`/api/debug/${adminSlug}/routing`, {
            method: 'POST',
            body: JSON.stringify({
                subpath_mode: document.getElementById('dbg-subpath-mode').value,
                manual_subpath: document.getElementById('dbg-manual-subpath').value,
                traccar_url_mode: document.getElementById('dbg-traccar-mode').value,
                manual_traccar_url: document.getElementById('dbg-manual-traccar').value,
            }),
        });
        showToast('Routing-Konfiguration gespeichert.');
    });
    document.getElementById('btn-dbg-update')?.addEventListener('click', async () => {
        const res = await apiJson(`/api/debug/${adminSlug}/update`, { method: 'POST', body: '{}' });
        document.getElementById('dbg-update-out').textContent = res.output || '';
        showToast(res.ok ? 'Update abgeschlossen.' : 'Update mit Fehler beendet.', !res.ok);
    });
    document.getElementById('btn-dbg-restart')?.addEventListener('click', async () => {
        if (!confirm('Flask & Traccar jetzt neu starten?')) return;
        await apiJson(`/api/debug/${adminSlug}/restart`, { method: 'POST', body: '{}' });
        showToast('Neustart eingeleitet...');
    });
    document.getElementById('btn-dbg-logs-clear')?.addEventListener('click', async () => {
        await apiJson(`/api/debug/${adminSlug}/logs/clear`, { method: 'POST', body: '{}' });
        refreshDebug();
    });
    document.querySelectorAll('[data-log-toggle]').forEach((cb) => {
        cb.addEventListener('change', async () => {
            await apiJson(`/api/debug/${adminSlug}/logs`, {
                method: 'POST',
                body: JSON.stringify({ logging: { [cb.dataset.logToggle]: cb.checked } }),
            });
        });
    });
});
