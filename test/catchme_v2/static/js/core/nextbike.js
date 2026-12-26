/** Wiederverwendbarer Nextbike Live-Kartenlayer mit MarkerCluster & Toggle-Control. */
import { apiFetchJson, escapeHtml } from './api.js';

export function attachNextbikeControl({ map, queryString, storageKey = 'catchme_nextbike_layer' }) {
    let layer = null;
    let pollTimer = null;
    let enabled = false;

    function createLayer() {
        if (typeof L.markerClusterGroup === 'function') {
            return L.markerClusterGroup({
                disableClusteringAtZoom: 15,
                maxClusterRadius: 45,
                iconCreateFunction(cluster) {
                    return L.divIcon({
                        html: `<div class="map-pin-round" style="background:#0052A5;color:#fff;border:2px solid #fff;width:30px;height:30px;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:12px;box-shadow:0 2px 6px rgba(0,0,0,0.4);">${cluster.getChildCount()}</div>`,
                        className: 'nextbike-cluster-icon',
                        iconSize: [30, 30],
                    });
                },
            });
        }
        return L.layerGroup();
    }

    async function refresh() {
        if (!enabled) return;
        const { ok, data } = await apiFetchJson(`/api/nextbike/live?${queryString}`);
        if (!ok || !data || !data.success || !data.enabled) return;

        if (!layer) layer = createLayer().addTo(map);
        layer.clearLayers();
        const tsStr = data.updated_at ? new Date(data.updated_at).toLocaleTimeString('de-DE') : '';
        const markers = [];

        (data.places || []).forEach(p => {
            const popup = `
                <div style="text-align:center;min-width:140px;">
                    <b style="color:#0052A5;">🚲 ${escapeHtml(p.name || 'Nextbike')}</b><br>
                    Verfügbare Räder: <b>${p.bikes}</b><br>
                    ${p.is_station ? `Freie Bügel: <b>${p.free_racks}</b><br>` : '<span style="font-size:0.82em;color:#0052A5;">Free-Floating Rad</span><br>'}
                    ${tsStr ? `<span style="font-size:0.76em;color:#64748b;">Stand: ${tsStr}</span>` : ''}
                </div>
            `;
            if (p.is_station) {
                const empty = (p.bikes || 0) === 0;
                const icon = L.divIcon({
                    className: 'nextbike-station-icon',
                    html: `<div class="map-pin-round" style="background:${empty ? '#CBD5E1' : '#0052A5'};color:${empty ? '#475569' : '#FFFFFF'};border:${empty ? '2px dashed #64748B' : '2px solid #FFFFFF'};width:24px;height:24px;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:11px;box-shadow:0 1px 4px rgba(0,0,0,0.35);">${p.bikes}</div>`,
                    iconSize: [24, 24],
                    iconAnchor: [12, 12],
                });
                markers.push(L.marker([p.lat, p.lon], { icon }).bindPopup(popup));
            } else {
                markers.push(
                    L.circleMarker([p.lat, p.lon], {
                        radius: 5, color: '#0052A5', fillColor: '#0052A5', fillOpacity: 0.85, weight: 1.5,
                    }).bindPopup(popup)
                );
            }
        });

        if (typeof layer.addLayers === 'function') layer.addLayers(markers);
        else markers.forEach(m => layer.addLayer(m));
    }

    function setEnabled(state) {
        enabled = Boolean(state);
        try { localStorage.setItem(storageKey, enabled ? '1' : '0'); } catch {}
        if (enabled) {
            if (!layer) layer = createLayer().addTo(map);
            else if (!map.hasLayer(layer)) layer.addTo(map);
            refresh();
            if (!pollTimer) pollTimer = setInterval(refresh, 45000);
        } else {
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
            if (layer) {
                layer.clearLayers();
                if (map.hasLayer(layer)) map.removeLayer(layer);
            }
        }
    }

    let initialChecked = false;
    try { initialChecked = localStorage.getItem(storageKey) === '1'; } catch {}

    const Control = L.Control.extend({
        options: { position: 'topleft' },
        onAdd() {
            const container = L.DomUtil.create('div', 'leaflet-bar');
            container.style.background = '#FFFFFF';
            container.style.border = '2px solid #0052A5';
            container.style.padding = '5px 9px';
            container.style.fontSize = '12px';
            container.innerHTML = `
                <label style="margin:0;display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none;">
                    <input type="checkbox" ${initialChecked ? 'checked' : ''} style="margin:0;width:15px;height:15px;">
                    <span style="font-weight:900;color:#0052A5;">🚲 NEXTBIKE</span>
                </label>
            `;
            L.DomEvent.disableClickPropagation(container);
            L.DomEvent.disableScrollPropagation(container);
            container.querySelector('input').addEventListener('change', e => setEnabled(e.target.checked));
            return container;
        },
    });
    map.addControl(new Control());
    if (initialChecked) setEnabled(true);
}
