/**
 * Live 1-second phase timer bar + finished confetti trigger.
 */
import { formatDuration } from './api.js';

let currentPhaseInfo = null;
let confettiFired = false;

export function updateTimerPhase(phaseInfo) {
    currentPhaseInfo = phaseInfo;
    renderTimer();
}

function renderTimer() {
    const bar = document.getElementById('vcd-timer-bar');
    const labelEl = document.getElementById('vcd-timer-label');
    const clockEl = document.getElementById('vcd-timer-clock');
    if (!bar || !currentPhaseInfo) return;

    const p = currentPhaseInfo.phase || 'inactive';
    bar.className = `vcd-timer-bar vcd-timer-bar--${p}`;
    if (labelEl) {
        const halfBadge = currentPhaseInfo.is_second_half && p === 'game' ? ' (2. Halbzeit)' : (p === 'game' ? ' (1. Halbzeit)' : '');
        labelEl.textContent = (currentPhaseInfo.label || 'Status') + halfBadge;
    }

    const nowSec = Date.now() / 1000;
    let targetSec = null;
    if (p === 'inactive' || p === 'pre_game') targetSec = currentPhaseInfo.start_ts;
    else if (p === 'game') targetSec = currentPhaseInfo.end_ts;
    else if (p === 'post_game' && currentPhaseInfo.end_ts) targetSec = currentPhaseInfo.end_ts + 300;

    if (clockEl) {
        if (targetSec && targetSec > nowSec) {
            clockEl.textContent = formatDuration(targetSec - nowSec);
        } else if (p === 'finished') {
            clockEl.textContent = '00:00';
        } else {
            clockEl.textContent = '—';
        }
    }

    if (p === 'finished' && !confettiFired && typeof window.confetti === 'function') {
        confettiFired = true;
        try {
            window.confetti({ particleCount: 90, spread: 70, origin: { y: 0.6 } });
        } catch (_) {}
    }
}

export function startTimerLoop() {
    setInterval(renderTimer, 1000);
}
