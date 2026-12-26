import { apiFetchJson, escapeHtml, formatStopPoints, showToast } from '../core/api.js';

const cfg = window.__EDITOR_CONFIG__;
const adminSlug = cfg.adminSlug;
const basePoints = cfg.pointsStopReached;

let currentFilename = '';
let stopsData = {};
let currentEditKey = null;
let unsaved = false;
let currentGeomanMode = null;
let tempMarker = null;

const map = L.map('editor-map').setView([52.2688, 10.5267], 13);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(map);
const stopsLayer = L.layerGroup().addTo(map);
const gtfsLayer = L.layerGroup().addTo(map);
const geofenceLayer = L.layerGroup().addTo(map);

const el = id => document.getElementById(id);

function getStopIcon(factor) {
    let bg = '#049EAB', sym = '●', sz = 24;
    if (factor > 1) { bg = '#EB6502'; sym = '⭐'; sz = 28; }
    else if (factor < 1) { bg = '#4E8293'; sym = '⚠️'; sz = 26; }
    return L.divIcon({
        className: 'vcd-map-icon',
        html: `<div class="map-pin-round" style="background:${bg};width:${sz}px;height:${sz}px;border:2px solid #fff;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:900;box-shadow:0 2px 6px rgba(0,0,0,0.4);">${sym}</div>`,
        iconSize: [sz, sz], iconAnchor: [sz / 2, sz / 2],
    });
}

const gtfsIcon = L.divIcon({
    className: 'vcd-map-icon',
    html: '<div class="map-pin-round" style="background:#30667D;border:2px solid #AEC905;width:24px;height:24px;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;">🔍</div>',
    iconSize: [24, 24], iconAnchor: [12, 12],
});

const tempIcon = L.divIcon({
    className: 'vcd-map-icon',
    html: '<div class="map-pin-round" style="background:#C81E1E;width:16px;height:16px;border:3px solid #fff;box-shadow:0 0 8px rgba(0,0,0,0.5);"></div>',
    iconSize: [16, 16], iconAnchor: [8, 8],
});

function setUnsaved(flag) {
    unsaved = flag;
    const ind = el('save-status-indicator');
    if (ind) {
        ind.innerHTML = flag
            ? '<span style="color:var(--vcd-orange);font-weight:700;">● Ungespeicherte Änderungen</span>'
            : '<span style="color:var(--vcd-petrol-dark);">✓ Synchronisiert</span>';
    }
}

function isAltOpen() {
    return Boolean(el('alt-accordion')?.open);
}

function updatePreviews() {
    const st = el('input-stadtteil').value.trim();
    const nm = el('input-name').value.trim();
    el('preview-key').textContent = st && nm ? `${st}, ${nm}` : (nm || st || '—');

    const altNm = el('input-alt-name').value.trim();
    el('preview-alt-key').textContent = st && altNm ? `${st}, ${altNm}` : (altNm || '—');
}

['input-stadtteil', 'input-name', 'input-alt-name'].forEach(id => el(id)?.addEventListener('input', updatePreviews));

function clearForm() {
    currentEditKey = null;
    el('form-title').textContent = 'Haltestelle anlegen';
    ['input-stadtteil', 'input-name', 'input-lat', 'input-lon', 'input-alt-name', 'input-alt-lat', 'input-alt-lon'].forEach(id => { el(id).value = ''; });
    el('input-factor').value = '1.0';
    el('input-alt-factor').value = '1.0';
    el('input-alt-enabled').checked = false;
    if (el('alt-accordion')) el('alt-accordion').open = false;
    if (tempMarker) { map.removeLayer(tempMarker); tempMarker = null; }
    gtfsLayer.clearLayers();
    updatePreviews();
    document.querySelectorAll('.editor-stop-row').forEach(r => r.classList.remove('is-selected'));
}

function populateForm(key, data) {
    currentEditKey = key;
    el('form-title').textContent = `Bearbeiten: ${key}`;
    let st = '', nm = key;
    if (key.includes(',')) {
        const parts = key.split(',');
        st = parts[0].trim();
        nm = parts.slice(1).join(',').trim();
    }
    el('input-stadtteil').value = st;
    el('input-name').value = nm;
    el('input-factor').value = data.factor ?? 1.0;
    el('input-lat').value = data.lat;
    el('input-lon').value = data.lon;

    if (data.alternative && typeof data.alternative === 'object') {
        el('alt-accordion').open = true;
        el('input-alt-enabled').checked = true;
        const rawAlt = data.alternative.name || '';
        el('input-alt-name').value = rawAlt.includes(',') ? rawAlt.split(',').slice(1).join(',').trim() : rawAlt;
        el('input-alt-factor').value = data.alternative.factor ?? 1.0;
        el('input-alt-lat').value = data.alternative.lat ?? '';
        el('input-alt-lon').value = data.alternative.lon ?? '';
    } else {
        el('alt-accordion').open = false;
        el('input-alt-enabled').checked = false;
        el('input-alt-name').value = '';
        el('input-alt-factor').value = '1.0';
        el('input-alt-lat').value = '';
        el('input-alt-lon').value = '';
    }
    updatePreviews();
    map.flyTo([data.lat, data.lon], 16);
    document.querySelectorAll('.editor-stop-row').forEach(r => r.classList.toggle('is-selected', r.dataset.key === key));
}

function renderStops() {
    stopsLayer.clearLayers();
    const listEl = el('stops-list');
    const q = (el('filter-stops-input').value || '').trim().toLowerCase();
    const keys = Object.keys(stopsData).filter(k => !k.startsWith('_')).sort();
    el('stops-counter').textContent = String(keys.length);

    const bounds = [];
    let html = '';

    keys.forEach(key => {
        const s = stopsData[key];
        const f = Number.isNaN(parseFloat(s.factor)) ? 1 : parseFloat(s.factor);
        const lat = parseFloat(s.lat), lon = parseFloat(s.lon);

        if (!Number.isNaN(lat) && !Number.isNaN(lon)) {
            bounds.push([lat, lon]);
            const m = L.marker([lat, lon], { icon: getStopIcon(f) })
                .bindPopup(`<b>${escapeHtml(key)}</b><br>Faktor: ${f} (${formatStopPoints(f, basePoints)})`)
                .addTo(stopsLayer);
            m.on('click', () => populateForm(key, s));

            if (s.alternative && !Number.isNaN(parseFloat(s.alternative.lat))) {
                const aLat = parseFloat(s.alternative.lat), aLon = parseFloat(s.alternative.lon);
                bounds.push([aLat, aLon]);
                const altIcon = L.divIcon({
                    className: 'vcd-map-icon',
                    html: '<div class="map-pin-round" style="background:#4E8293;border:2px dashed #fff;width:22px;height:22px;display:flex;align-items:center;justify-content:center;font-size:10px;color:#fff;">🔄</div>',
                    iconSize: [22, 22], iconAnchor: [11, 11],
                });
                L.marker([aLat, aLon], { icon: altIcon }).on('click', () => populateForm(key, s)).addTo(stopsLayer);
                L.polyline([[lat, lon], [aLat, aLon]], { color: '#4E8293', weight: 2, dashArray: '4,4' }).addTo(stopsLayer);
            }
        }

        if (!q || key.toLowerCase().includes(q)) {
            html += `
                <div class="editor-stop-row ${currentEditKey === key ? 'is-selected' : ''}" data-key="${escapeHtml(key)}">
                    <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                        <span class="badge ${f > 1 ? 'badge-catcher' : (f < 1 ? '' : 'badge-petrol')}">${f}x</span>
                        ${s.alternative ? '<span class="badge">Alt</span> ' : ''}
                        ${escapeHtml(key)}
                    </span>
                    <button type="button" class="btn btn-sm btn-danger" style="padding:2px 7px;" data-del-stop="${escapeHtml(key)}">✕</button>
                </div>
            `;
        }
    });

    listEl.innerHTML = html || '<div style="padding:12px;color:var(--vcd-ink-muted);text-align:center;">Keine Haltestellen</div>';
    if (bounds.length && !currentEditKey) map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
}

function renderGeofences() {
    geofenceLayer.clearLayers();
    const outer = stopsData._geofence_outer;
    const excl = stopsData._geofence_exclusion;

    if (Array.isArray(outer) && outer.length >= 3) {
        el('outer-status-text').innerHTML = `<b style="color:var(--vcd-orange);">Definiert (${outer.length} Pkt.)</b>`;
        el('btn-delete-outer').style.display = 'inline-flex';
        L.polygon(outer, { color: '#EB6502', weight: 3, fill: false }).bindTooltip('Spielfeldbegrenzung', { sticky: true }).addTo(geofenceLayer);
    } else {
        el('outer-status-text').textContent = 'Nicht definiert';
        el('btn-delete-outer').style.display = 'none';
    }

    if (Array.isArray(excl) && excl.length > 0) {
        el('exclusion-count-text').innerHTML = `<b style="color:var(--vcd-danger);">${excl.length} aktiv</b>`;
        el('btn-delete-all-exclusion').style.display = 'inline-flex';
        excl.forEach((zone, idx) => {
            if (Array.isArray(zone) && zone.length >= 3) {
                L.polygon(zone, { color: '#C81E1E', weight: 2, fillColor: 'url(#red-hatch)', fillOpacity: 1 })
                    .bindPopup(`<b>Sperrzone ${idx + 1}</b><br><button type="button" class="btn btn-sm btn-danger" style="margin-top:6px;" data-del-excl="${idx}">Löschen</button>`)
                    .addTo(geofenceLayer);
            }
        });
    } else {
        el('exclusion-count-text').textContent = '0 definiert';
        el('btn-delete-all-exclusion').style.display = 'none';
    }
}

map.on('click', e => {
    if (currentGeomanMode) return;
    const lat = Number(e.latlng.lat.toFixed(6));
    const lon = Number(e.latlng.lng.toFixed(6));
    if (isAltOpen()) {
        el('input-alt-lat').value = lat;
        el('input-alt-lon').value = lon;
        showToast(`Alt-Koordinaten: ${lat}, ${lon}`, 'info', 2000);
    } else {
        el('input-lat').value = lat;
        el('input-lon').value = lon;
        showToast(`Koordinaten: ${lat}, ${lon}`, 'info', 2000);
    }
    if (tempMarker) map.removeLayer(tempMarker);
    tempMarker = L.marker([lat, lon], { icon: tempIcon }).addTo(map);
});

el('btn-draw-outer')?.addEventListener('click', () => {
    currentGeomanMode = 'outer';
    el('geofence-action-hint').style.display = 'block';
    el('geofence-action-hint').textContent = 'Spielfeldbegrenzung zeichnen: Eckpunkte anklicken, mit erstem Punkt schließen.';
    map.pm.enableDraw('Polygon', { snappable: true, pathOptions: { color: '#EB6502', weight: 3, fill: false } });
});

el('btn-draw-exclusion')?.addEventListener('click', () => {
    currentGeomanMode = 'exclusion';
    el('geofence-action-hint').style.display = 'block';
    el('geofence-action-hint').textContent = 'Sperrzone zeichnen: Eckpunkte anklicken, mit erstem Punkt schließen.';
    map.pm.enableDraw('Polygon', { snappable: true, pathOptions: { color: '#C81E1E', weight: 2, fillColor: 'url(#red-hatch)', fillOpacity: 1 } });
});

map.on('pm:create', e => {
    const raw = e.layer.getLatLngs();
    const arr = Array.isArray(raw[0]) ? raw[0] : raw;
    const coords = arr.map(pt => [Number(pt.lat.toFixed(6)), Number(pt.lng.toFixed(6))]);
    map.removeLayer(e.layer);
    if (currentGeomanMode === 'outer') {
        stopsData._geofence_outer = coords;
        showToast('Spielfeldbegrenzung erfasst.', 'ok');
    } else if (currentGeomanMode === 'exclusion') {
        if (!Array.isArray(stopsData._geofence_exclusion)) stopsData._geofence_exclusion = [];
        stopsData._geofence_exclusion.push(coords);
        showToast('Sperrzone erfasst.', 'ok');
    }
    currentGeomanMode = null;
    el('geofence-action-hint').style.display = 'none';
    setUnsaved(true);
    renderGeofences();
});
map.on('pm:drawend', () => { currentGeomanMode = null; el('geofence-action-hint').style.display = 'none'; });

el('btn-delete-outer')?.addEventListener('click', () => {
    if (!confirm('Spielfeldbegrenzung löschen?')) return;
    delete stopsData._geofence_outer;
    setUnsaved(true);
    renderGeofences();
});
el('btn-delete-all-exclusion')?.addEventListener('click', () => {
    if (!confirm('Alle Sperrzonen löschen?')) return;
    delete stopsData._geofence_exclusion;
    setUnsaved(true);
    renderGeofences();
});

el('btn-apply-stop')?.addEventListener('click', () => {
    const st = el('input-stadtteil').value.trim();
    const nm = el('input-name').value.trim();
    const lat = parseFloat(el('input-lat').value);
    const lon = parseFloat(el('input-lon').value);
    const f = Number.isNaN(parseFloat(el('input-factor').value)) ? 1 : parseFloat(el('input-factor').value);

    if (!nm || Number.isNaN(lat) || Number.isNaN(lon)) {
        showToast('Bitte Name sowie gültige Koordinaten angeben.', 'warn');
        return;
    }
    const finalKey = st ? `${st}, ${nm}` : nm;
    const obj = { lat, lon, factor: f };

    if (el('input-alt-enabled').checked) {
        const aNm = el('input-alt-name').value.trim();
        const aLat = parseFloat(el('input-alt-lat').value);
        const aLon = parseFloat(el('input-alt-lon').value);
        const aF = Number.isNaN(parseFloat(el('input-alt-factor').value)) ? 1 : parseFloat(el('input-alt-factor').value);
        if (!aNm || Number.isNaN(aLat) || Number.isNaN(aLon)) {
            showToast('Bitte vollständige Daten für die Alternativ-Haltestelle angeben.', 'warn');
            return;
        }
        obj.alternative = { name: st ? `${st}, ${aNm}` : aNm, lat: aLat, lon: aLon, factor: aF };
    }

    if (currentEditKey && currentEditKey !== finalKey) delete stopsData[currentEditKey];
    stopsData[finalKey] = obj;
    setUnsaved(true);
    clearForm();
    renderStops();
    showToast(`"${finalKey}" übernommen.`, 'ok');
});

el('btn-clear-form')?.addEventListener('click', clearForm);
el('filter-stops-input')?.addEventListener('input', renderStops);

document.addEventListener('click', e => {
    const delStop = e.target.closest('[data-del-stop]');
    if (delStop) {
        e.stopPropagation();
        const k = delStop.dataset.delStop;
        if (confirm(`Haltestelle "${k}" löschen?`)) {
            delete stopsData[k];
            if (currentEditKey === k) clearForm();
            setUnsaved(true);
            renderStops();
        }
        return;
    }
    const row = e.target.closest('.editor-stop-row');
    if (row && stopsData[row.dataset.key]) {
        populateForm(row.dataset.key, stopsData[row.dataset.key]);
        return;
    }
    const delEx = e.target.closest('[data-del-excl]');
    if (delEx) {
        const idx = parseInt(delEx.dataset.delExcl, 10);
        stopsData._geofence_exclusion?.splice(idx, 1);
        setUnsaved(true);
        renderGeofences();
        map.closePopup();
    }
});

// --- GTFS SUCHE ---
async function searchGtfs(isAlt) {
    const stadt = el('input-stadt').value.trim();
    const stadtteil = el('input-stadtteil').value.trim();
    const name = isAlt ? el('input-alt-name').value.trim() : el('input-name').value.trim();
    if (!stadt && !stadtteil && !name) { showToast('Bitte Suchbegriff eingeben.', 'warn'); return; }

    gtfsLayer.clearLayers();
    const { ok, data } = await apiFetchJson('/api/search_gtfs', {
        method: 'POST',
        body: { admin_slug: adminSlug, stadt, stadtteil, name },
    });
    if (!ok || !Array.isArray(data)) {
        showToast(data?.error || 'GTFS-Suche fehlgeschlagen (stops.txt vorhanden?).', 'err', 5000);
        return;
    }
    if (data.length === 0) { showToast('Keine GTFS-Treffer gefunden.', 'warn'); return; }

    const bounds = [];
    data.forEach(item => {
        bounds.push([item.lat, item.lon]);
        const m = L.marker([item.lat, item.lon], { icon: gtfsIcon })
            .bindPopup(`<b>${escapeHtml(item.name)}</b><br>${item.lat.toFixed(5)}, ${item.lon.toFixed(5)}`)
            .addTo(gtfsLayer);
        m.on('click', () => {
            if (isAltOpen()) {
                el('input-alt-lat').value = item.lat;
                el('input-alt-lon').value = item.lon;
                if (!el('input-alt-name').value.trim()) {
                    el('input-alt-name').value = item.name.includes(',') ? item.name.split(',').slice(1).join(',').trim() : item.name;
                    updatePreviews();
                }
            } else {
                el('input-lat').value = item.lat;
                el('input-lon').value = item.lon;
                if (!el('input-name').value.trim()) {
                    el('input-name').value = item.name.includes(',') ? item.name.split(',').slice(1).join(',').trim() : item.name;
                    updatePreviews();
                }
            }
            showToast(`GTFS übernommen: ${item.name}`, 'ok', 2000);
        });
    });
    map.fitBounds(bounds, { padding: [40, 40], maxZoom: 16 });
    showToast(`${data.length} GTFS-Treffer auf der Karte angezeigt.`, 'ok');
}

el('btn-search-gtfs')?.addEventListener('click', () => searchGtfs(false));
el('btn-search-gtfs-alt')?.addEventListener('click', () => searchGtfs(true));

// --- DATENSÄTZE ---
async function loadDataset(filename) {
    if (unsaved && !confirm('Ungespeicherte Änderungen verwerfen?')) {
        el('dataset-select').value = currentFilename;
        return;
    }
    const { ok, data } = await apiFetchJson(`/api/stop_dataset/${encodeURIComponent(filename)}?admin_slug=${encodeURIComponent(adminSlug)}`);
    if (!ok || !data) { showToast('Datensatz konnte nicht geladen werden.', 'err'); return; }
    currentFilename = filename;
    stopsData = data;
    setUnsaved(false);
    clearForm();
    renderStops();
    renderGeofences();
}

async function initDatasets() {
    const { ok, data } = await apiFetchJson(`/api/stop_datasets?admin_slug=${encodeURIComponent(adminSlug)}`);
    if (!ok || !Array.isArray(data) || data.length === 0) return;
    const sel = el('dataset-select');
    sel.innerHTML = data.map(f => `<option value="${escapeHtml(f)}">${escapeHtml(f)}</option>`).join('');
    const def = data.includes('Braunschweig.json') ? 'Braunschweig.json' : data[0];
    sel.value = def;
    await loadDataset(def);
}

el('dataset-select')?.addEventListener('change', e => loadDataset(e.target.value));

el('btn-create-dataset')?.addEventListener('click', () => {
    let fn = (el('new-dataset-name').value || '').trim();
    if (!fn) { showToast('Bitte Dateinamen eingeben.', 'warn'); return; }
    if (!fn.endsWith('.json')) fn += '.json';
    const sel = el('dataset-select');
    if (!Array.from(sel.options).some(o => o.value === fn)) {
        sel.add(new Option(fn, fn));
    }
    sel.value = fn;
    currentFilename = fn;
    stopsData = {};
    setUnsaved(true);
    clearForm();
    renderStops();
    renderGeofences();
    el('new-dataset-name').value = '';
    showToast(`Neuer Datensatz "${fn}" angelegt. Jetzt Haltestellen hinzufügen & speichern.`, 'ok');
});

el('btn-save-server')?.addEventListener('click', async () => {
    if (!currentFilename) return;
    const { ok, data } = await apiFetchJson('/api/save_stop_dataset', {
        method: 'POST',
        body: { admin_slug: adminSlug, filename: currentFilename, data: stopsData },
    });
    if (ok && data?.success) {
        setUnsaved(false);
        showToast(`Datensatz "${data.filename}" (${data.count} Haltestellen) gespeichert.`, 'ok');
    } else {
        showToast(data?.error || 'Speichern fehlgeschlagen.', 'err');
    }
});

initDatasets();
