/** Synchronisierter Spielphasen-Timer mit sicherem Phasenwechsel-Reload. */
import { formatDurationMs } from './api.js';

export function createGameTimer({
    elementId,
    serverNowIso,
    startIso,
    endIso,
    midIso,
    enableSwap = true,
    roleHint = null,
    onTick = null,
    autoReloadOnPhaseChange = true,
}) {
    let serverOffset = 0;
    let startTs = 0;
    let endTs = 0;
    let midTs = 0;
    let postEndTs = 0;
    let lastLogicalPhase = null;
    let reloadScheduled = false;

    if (serverNowIso && startIso && endIso) {
        serverOffset = new Date(serverNowIso).getTime() - Date.now();
        startTs = new Date(startIso).getTime();
        endTs = new Date(endIso).getTime();
        postEndTs = endTs + 5 * 60 * 1000;
        if (midIso && midIso !== 'None') {
            midTs = new Date(midIso).getTime();
        }
    }

    function getNowMs() {
        return Date.now() + serverOffset;
    }

    function syncServerNow(isoStr) {
        if (!isoStr) return;
        const parsed = new Date(isoStr).getTime();
        if (!Number.isNaN(parsed)) {
            serverOffset = parsed - Date.now();
        }
    }

    function tick() {
        const el = document.getElementById(elementId);
        const now = getNowMs();

        if (el) {
            el.classList.remove('is-live', 'is-pre', 'is-post');
            if (!startTs || !endTs) {
                el.textContent = 'Aktuell ist kein Spielzeitraum konfiguriert.';
            } else {
                const preStartTs = startTs - 5 * 60 * 1000;
                const startFmt = new Date(startTs).toLocaleString('de-DE', {
                    weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
                }) + ' Uhr';

                if (now < preStartTs) {
                    let msg = `Spiel in Vorbereitung · Start: ${startFmt}`;
                    if (roleHint === 'läufer') msg += ' · Haltestellen ab 5 Min. vor Start';
                    el.textContent = msg;
                } else if (now < startTs) {
                    el.textContent = `PRE-GAME · Start in ${formatDurationMs(startTs - now)}`;
                    el.classList.add('is-pre');
                } else if (now <= endTs) {
                    let msg = `SPIEL AKTIV · Ende in ${formatDurationMs(endTs - now)}`;
                    if (enableSwap && midTs && now < midTs) {
                        msg += ` | Rollentausch in ${formatDurationMs(midTs - now)}`;
                    }
                    el.textContent = msg;
                    el.classList.add('is-live');
                } else if (now <= postEndTs) {
                    el.textContent = `POST-GAME · Nachträge noch ${formatDurationMs(postEndTs - now)} möglich`;
                    el.classList.add('is-post');
                } else {
                    el.textContent = 'SPIELRUNDE ABGESCHLOSSEN';
                }
            }
        }

        if (typeof onTick === 'function') {
            onTick(now);
        }

        if (autoReloadOnPhaseChange && startTs && endTs) {
            const preStartTs = startTs - 5 * 60 * 1000;
            let logical = 'inactive';
            if (now >= startTs - 30 * 60000 + 2000 && now < preStartTs + 2000) logical = 'roles_assigned';
            else if (now >= preStartTs + 2000 && now < startTs + 2000) logical = 'pre_game';
            else if (now >= startTs + 2000 && now <= endTs + 2000) {
                logical = enableSwap && midTs && now >= midTs + 2000 ? 'game_second_half' : 'game_first_half';
            } else if (now > endTs + 2000 && now <= postEndTs + 2000) logical = 'post_game';
            else if (now > postEndTs + 2000) logical = 'finished';

            if (lastLogicalPhase !== null && lastLogicalPhase !== logical && !reloadScheduled) {
                reloadScheduled = true;
                window.location.reload();
            }
            lastLogicalPhase = logical;
        }
    }

    const intervalId = setInterval(tick, 1000);
    tick();

    return {
        getNowMs,
        syncServerNow,
        getStartTs: () => startTs,
        stop: () => clearInterval(intervalId),
    };
}
