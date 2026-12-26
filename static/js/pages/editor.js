/**
 * Stop Dataset & Geofencing Editor: Leaflet-Geoman polygons, GTFS search, alternative pairs, JSON save.
 */
import { apiJson, escapeHtml, showToast } from '../core/api.js';
import { initAccordions } from '../core/accordion.js';
import { createVcdMap, makePinIcon } from '../core/map.js';

const adminSlug = window.EDITOR_CTX.adminSlug;
let map = null;
let stopsLayer = null;
let currentDatasetName = window.EDITOR_CTX.activeDataset || 'Braunschweig.json';
let currentData = {};
let outerPolyLayer = null;
let exclusionLayers = [];

function renderEditorMap() {
    stopsLayer.clearLayers();
    if (outerPolyLayer) { map.removeLayer(outerPolyLayer); outerPolyLayer = null; }
    exclusionLayers.forEach((l) => map.removeLayer(l));
    exclusionLayers = [];

    if (Array.isArray(currentData._geofence_outer) && currentData._geofence_outer.length >= 3) {
        outerPolyLayer = L.polygon(currentData._geofence_outer, { color: '#EB6502', weight: 3, fillOpacity: 0.05 }).addTo(map);
        outerPolyLayer.pm?.enable();
    }
    if (Array.isArray(currentData._geofence_exclusion)) {
        currentData._geofence_exclusion.forEach((ex) => {
            const coords = Array.isArray(ex) ? ex : ex.coords;
            if (Array.isArray(coords) && coords.length >= 3) {
                const l = L.polygon(coords, { color: '#C92A2A', weight: 2, fillOpacity: 0.2 }).addTo(map);
                exclusionLayers.push(l);
            }
        });
    }

    const keys = Object.keys(currentData).filter((k) => !k.startsWith('_')).sort();
    const listBox = document.getElementById('editor-stops-list');
    const itemsHtml = [];

    keys.forEach((k) => {
        const s = currentData[k];
        if (!s || s.lat === undefined) return;
        const m = L.marker([s.lat, s.lon], { icon: makePinIcon(`${k} (${s.factor || 1}×)`, '#049EAB', '#FFFFFF') }).addTo(stopsLayer);
        m.bindPopup(`<b>${escapeHtml(k)}</b><br>Faktor: ${s.factor || 1}×${s.alternative ? `<br>Alt: ${escapeHtml(s.alternative.name)}` : ''}`);

        if (s.alternative && s.alternative.lat !== undefined) {
            L.marker([s.alternative.lat, s.alternative.lon], { icon: makePinIcon(`ALT: ${s.alternative.name}`, '#4E8293', '#FFFFFF') }).addTo(stopsLayer);
        }

        itemsHtml.push(`<div style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--vcd-border);gap:6px;">
            <div><strong>${escapeHtml(k)}</strong> <small>(${s.factor || 1}×)</small>${s.alternative ? `<br><small>Alt: ${escapeHtml(s.alternative.name)} (${s.alternative.factor || 1}×)</small>` : ''}</div>
            <button class="vcd-btn vcd-btn--sm vcd-btn--danger" data-del-stop="${escapeHtml(k)}">×</button>
        </div>`);
    });

    if (listBox) {
        listBox.innerHTML = itemsHtml.join('') || '<p>Keine Haltestellen.</p>';
        listBox.querySelectorAll('[data-del-stop]').forEach((btn) => {
            btn.addEventListener('click', () => {
                delete currentData[btn.dataset.delStop];
                renderEditorMap();
            });
        });
    }

    if (keys.length) {
        const first = currentData[keys[0]];
        map.setView([first.lat, first.lon], 13);
    }
}

async function loadDataset(filename) {
    try {
        const res = await apiJson(`/api/admin/${adminSlug}/datasets/${encodeURIComponent(filename)}`);
        currentDatasetName = filename;
        currentData = res.data || {};
        renderEditorMap();
        showToast(`Datensatz ${filename} geladen.`);
    } catch (err) { showToast(err.message, true); }
}

document.addEventListener('DOMContentLoaded', () => {
    initAccordions('editor');
    map = createVcdMap('editor-map');
    stopsLayer = L.layerGroup().addTo(map);

    if (map.pm) {
        map.pm.addControls({
            position: 'topleft',
            drawMarker: false,
            drawCircle: false,
            drawCircleMarker: false,
            drawPolyline: false,
            drawRectangle: false,
            drawText: false,
            drawPolygon: true,
            editMode: true,
            removalMode: true,
        });
        map.on('pm:create', (e) => {
            const latlngs = e.layer.getLatLngs()[0].map((p) => [Number(p.lat.toFixed(6)), Number(p.lng.toFixed(6))]);
            const mode = document.getElementById('geofence-draw-type').value;
            if (mode === 'outer') {
                currentData._geofence_outer = latlngs;
            } else {
                if (!Array.isArray(currentData._geofence_exclusion)) currentData._geofence_exclusion = [];
                currentData._geofence_exclusion.push(latlngs);
            }
            map.removeLayer(e.layer);
            renderEditorMap();
        });
    }

    map.on('click', (ev) => {
        if (!document.getElementById('chk-click-add')?.checked) return;
        document.getElementById('stop-lat').value = ev.latlng.lat.toFixed(6);
        document.getElementById('stop-lon').value = ev.latlng.lng.toFixed(6);
    });

    document.getElementById('btn-load-dataset')?.addEventListener('click', () => {
        loadDataset(document.getElementById('dataset-select').value);
    });

    document.getElementById('btn-new-dataset')?.addEventListener('click', () => {
        const name = prompt('Dateiname für neuen Datensatz (z. B. Hannover.json):');
        if (!name) return;
        const fn = name.endsWith('.json') ? name : name + '.json';
        currentDatasetName = fn;
        currentData = {};
        renderEditorMap();
        showToast(`Neuer Datensatz ${fn} vorbereitet (zum Anlegen speichern).`);
    });

    document.getElementById('btn-save-dataset')?.addEventListener('click', async () => {
        try {
            await apiJson(`/api/admin/${adminSlug}/datasets/${encodeURIComponent(currentDatasetName)}`, {
                method: 'PUT',
                body: JSON.stringify(currentData),
            });
            showToast(`Datensatz ${currentDatasetName} gespeichert!`);
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('form-add-stop')?.addEventListener('submit', (ev) => {
        ev.preventDefault();
        const name = document.getElementById('stop-name').value.trim();
        const lat = parseFloat(document.getElementById('stop-lat').value);
        const lon = parseFloat(document.getElementById('stop-lon').value);
        const factor = parseFloat(document.getElementById('stop-factor').value || '1');
        if (!name || Number.isNaN(lat) || Number.isNaN(lon)) return showToast('Name und Koordinaten erforderlich.', true);

        const entry = { lat, lon, factor };
        const altName = document.getElementById('alt-name').value.trim();
        const altLat = parseFloat(document.getElementById('alt-lat').value);
        const altLon = parseFloat(document.getElementById('alt-lon').value);
        const altFactor = parseFloat(document.getElementById('alt-factor').value || String(factor));
        if (altName && !Number.isNaN(altLat) && !Number.isNaN(altLon)) {
            entry.alternative = { name: altName, lat: altLat, lon: altLon, factor: altFactor };
        }
        currentData[name] = entry;
        renderEditorMap();
        ev.target.reset();
    });

    document.getElementById('btn-gtfs-search')?.addEventListener('click', async () => {
        const q = document.getElementById('gtfs-query').value.trim();
        const c = map.getCenter();
        try {
            const res = await apiJson(`/api/admin/${adminSlug}/gtfs/search?q=${encodeURIComponent(q)}&lat=${c.lat}&lon=${c.lng}`);
            const box = document.getElementById('gtfs-results');
            box.innerHTML = res.stops.map((s) => `<div style="display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid var(--vcd-border);">
                <div><strong>${escapeHtml(s.name)}</strong><br><small>${s.lat.toFixed(5)}, ${s.lon.toFixed(5)} (${Math.round(s.distance_m || 0)} m)</small></div>
                <button type="button" class="vcd-btn vcd-btn--sm vcd-btn--green" data-gtfs-pick='${escapeHtml(JSON.stringify(s))}'>Übernehmen</button>
            </div>`).join('') || '<p>Keine GTFS-Treffer.</p>';
            box.querySelectorAll('[data-gtfs-pick]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    const s = JSON.parse(btn.dataset.gtfsPick);
                    document.getElementById('stop-name').value = s.name;
                    document.getElementById('stop-lat').value = s.lat;
                    document.getElementById('stop-lon').value = s.lon;
                });
            });
        } catch (err) { showToast(err.message, true); }
    });

    document.getElementById('btn-clear-geofence')?.addEventListener('click', () => {
        delete currentData._geofence_outer;
        delete currentData._geofence_exclusion;
        renderEditorMap();
    });

    loadDataset(currentDatasetName);
});
