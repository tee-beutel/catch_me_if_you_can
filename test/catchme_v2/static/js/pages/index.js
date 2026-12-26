import { apiFetchJson, apiUrl, escapeHtml, formatClock, showToast } from '../core/api.js';
import { createGameTimer } from '../core/timer.js';

const cfg = window.__INDEX_CONFIG__ || {};
const timer = createGameTimer({
    elementId: 'top-timer',
    serverNowIso: cfg.nowTime,
    startIso: cfg.startTime,
    endIso: cfg.endTime,
    midIso: cfg.midTime,
    enableSwap: cfg.enableSwap,
});

function renderLeaderboard(rows) {
    const tbody = document.getElementById('leaderboard-tbody');
    if (!tbody) return;
    if (!rows || rows.length === 0) {
        tbody.innerHTML = '<tr><td colspan="3" style="text-align:center;color:var(--vcd-ink-muted);">Noch keine Teams im Spiel.</td></tr>';
        return;
    }
    tbody.innerHTML = rows.map((entry, idx) => `
        <tr>
            <td><b>#${idx + 1}</b></td>
            <td>
                ${escapeHtml(entry.display_name)}
                <span class="badge role-${escapeHtml(entry.role)}" style="margin-left:6px;">${escapeHtml(entry.role)}</span>
            </td>
            <td style="font-weight:900;color:var(--vcd-petrol-dark);">${entry.score}</td>
        </tr>
    `).join('');
}

function renderTicker(logs) {
    const container = document.getElementById('ticker-content');
    if (!container) return;
    const events = [];
    (logs || []).forEach(log => {
        if (['stop', 'bonus_points', 'catch', 'bounty_reward', 'admin_catch', 'powerup'].includes(log.type) ||
            (log.type === 'system' && log.desc && (log.desc.includes('HALBZEIT') || log.desc.includes('Rollen')))) {
            events.push({
                ts: new Date(log.actual_timestamp || log.timestamp).getTime(),
                text: log.desc,
                type: log.type,
                hasActual: Boolean(log.actual_timestamp),
            });
        }
    });

    const startTs = timer.getStartTs();
    if (startTs) {
        const now = timer.getNowMs();
        const preStartTs = startTs - 5 * 60 * 1000;
        const catchersStartTs = startTs + 5 * 60 * 1000;
        if (now >= preStartTs) {
            events.push({ ts: preStartTs, text: 'LÄUFER STARTEN! Die Läufer dürfen jetzt loslaufen.', type: 'system', hasActual: false });
        }
        if (now >= catchersStartTs) {
            events.push({ ts: catchersStartTs, text: 'FÄNGER STARTEN! Die Fänger dürfen die Verfolgung aufnehmen.', type: 'system', hasActual: false });
        }
    }

    events.sort((a, b) => b.ts - a.ts);
    if (events.length === 0) {
        container.innerHTML = '<div class="ticker-row" style="text-align:center;color:var(--vcd-ink-muted);">Noch keine Ereignisse im Spiel.</div>';
        return;
    }

    container.innerHTML = events.map(ev => {
        const timeColor = ev.hasActual ? 'var(--vcd-success)' : 'var(--vcd-petrol-dark)';
        const sysStyle = ev.type === 'system' ? 'font-weight:700;color:var(--vcd-orange);' : '';
        return `<div class="ticker-row"><span class="ticker-ts" style="color:${timeColor};">[${escapeHtml(formatClock(ev.ts))}]</span><span style="${sysStyle}">${escapeHtml(ev.text)}</span></div>`;
    }).join('');
}

renderTicker(cfg.initialLogs || []);

async function pollPublicData() {
    const { ok, data } = await apiFetchJson('/api/ticker_data');
    if (ok && data?.success) {
        renderLeaderboard(data.leaderboard);
        renderTicker(data.action_log);
    }
}
setInterval(pollPublicData, 10000);

document.getElementById('team-login-form')?.addEventListener('submit', async e => {
    e.preventDefault();
    const teamId = document.getElementById('team-select')?.value;
    const pin = document.getElementById('team-pin')?.value?.trim();
    if (!teamId || !pin) {
        showToast('Bitte Team auswählen und PIN eingeben.', 'warn');
        return;
    }
    const { ok, data } = await apiFetchJson('/api/login_team', {
        method: 'POST',
        body: { team_id: teamId, pin },
    });
    if (ok && data?.success) {
        window.location.href = apiUrl(`/team/${data.slug}`);
    } else {
        showToast(data?.error || 'Login fehlgeschlagen.', 'err');
    }
});

document.getElementById('admin-login-form')?.addEventListener('submit', async e => {
    e.preventDefault();
    const password = document.getElementById('admin-pass')?.value?.trim();
    if (!password) {
        showToast('Bitte Admin-Passwort eingeben.', 'warn');
        return;
    }
    const { ok, data } = await apiFetchJson('/api/login_admin', {
        method: 'POST',
        body: { password },
    });
    if (ok && data?.success) {
        window.location.href = apiUrl(data.redirect_url);
    } else {
        showToast(data?.error || 'Falsches Passwort.', 'err');
    }
});
