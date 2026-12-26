/**
 * Public Index Page: live leaderboard & ticker sync, team & admin login, phase-dependent replay link.
 */
import { apiJson, escapeHtml, formatTime, showToast, syncPoll, url } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';
import { SectionDiff } from '../core/state.js';
import { startTimerLoop, updateTimerPhase } from '../core/timer.js';

const diff = new SectionDiff();

function renderLeaderboard(board) {
    const tbody = document.getElementById('index-leaderboard-body');
    if (!tbody) return;
    if (!board.length) {
        tbody.innerHTML = '<tr><td colspan="4">Noch keine aktiven Teams.</td></tr>';
        return;
    }
    tbody.innerHTML = board
        .map((row, idx) => {
            const roleBadge = row.role === 'runner'
                ? '<span class="vcd-badge vcd-badge--runner">Läufer</span>'
                : row.role === 'catcher'
                    ? '<span class="vcd-badge vcd-badge--catcher">Fänger</span>'
                    : '<span class="vcd-badge">Offen</span>';
            return `<tr>
                <td><strong>#${idx + 1}</strong></td>
                <td>${escapeHtml(row.display_name)}</td>
                <td>${roleBadge}</td>
                <td><strong>${row.score}</strong></td>
            </tr>`;
        })
        .join('');
}

function renderTicker(items) {
    const list = document.getElementById('index-ticker-list');
    if (!list) return;
    if (!items.length) {
        list.innerHTML = '<li style="color:var(--vcd-text-muted);">Noch keine Spielereignisse.</li>';
        return;
    }
    list.innerHTML = items
        .map((it) => `<li><strong>${formatTime(it.actual_at)}</strong> — ${escapeHtml(it.description)}${it.is_late ? ' <span class="vcd-badge">Nachmeldung</span>' : ''}</li>`)
        .join('');
}

async function pollPublic() {
    try {
        const res = await syncPoll('/api/public/sync');
        if (!res.changed || !res.data) return;
        const d = res.data;
        updateTimerPhase(d.phase);
        if (diff.hasChanged('leaderboard', d.leaderboard)) renderLeaderboard(d.leaderboard);
        if (diff.hasChanged('ticker', d.ticker)) renderTicker(d.ticker);
        const replayBox = document.getElementById('index-replay-box');
        if (replayBox && diff.hasChanged('replay', d.replay_public)) {
            replayBox.innerHTML = d.replay_public
                ? `<a class="vcd-btn vcd-btn--green" href="${url('/replay')}">Replay öffnen</a>`
                : '<span class="vcd-badge">Replay ab Halbzeit verfügbar</span>';
        }
    } catch (_) {}
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions('index');
    startTimerLoop();

    const teamForm = document.getElementById('team-login-form');
    if (teamForm) {
        teamForm.addEventListener('submit', async (ev) => {
            ev.preventDefault();
            const team_name = document.getElementById('login-team-name').value.trim();
            const pin = document.getElementById('login-team-pin').value.trim();
            try {
                const res = await apiJson('/api/login_team', {
                    method: 'POST',
                    body: JSON.stringify({ team_name, pin }),
                });
                window.location.href = res.redirect_url;
            } catch (err) {
                showToast(err.message, true);
            }
        });
    }

    const adminForm = document.getElementById('admin-login-form');
    if (adminForm) {
        adminForm.addEventListener('submit', async (ev) => {
            ev.preventDefault();
            const password = document.getElementById('login-admin-pw').value;
            try {
                const res = await apiJson('/api/login_admin', {
                    method: 'POST',
                    body: JSON.stringify({ password }),
                });
                window.location.href = res.redirect_url;
            } catch (err) {
                showToast(err.message, true);
            }
        });
    }

    pollPublic();
    setInterval(pollPublic, 5000);
});
