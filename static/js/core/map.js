/**
 * Shared Leaflet 1.9.4 map utilities (OSM tiles, geofence layers, stop/team markers).
 */
import { escapeHtml } from './api.js';

export function createVcdMap(containerId, center = [52.2689, 10.5268], zoom = 13) {
    const map = L.map(containerId, { zoomControl: true }).setView(center, zoom);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; OpenStreetMap',
    }).addTo(map);
    return map;
}

export function renderGeofenceLayer(layerGroup, geofence) {
    layerGroup.clearLayers();
    if (!geofence) return;
    if (Array.isArray(geofence.outer) && geofence.outer.length >= 3) {
        L.polygon(geofence.outer, {
            color: '#EB6502',
            weight: 3,
            fillOpacity: 0.03,
            dashArray: '6 4',
        }).addTo(layerGroup);
    }
    if (Array.isArray(geofence.exclusions)) {
        geofence.exclusions.forEach((ex) => {
            const coords = Array.isArray(ex) ? ex : ex.coords;
            if (Array.isArray(coords) && coords.length >= 3) {
                L.polygon(coords, {
                    color: '#C92A2A',
                    weight: 2,
                    fillColor: '#C92A2A',
                    fillOpacity: 0.18,
                }).addTo(layerGroup);
            }
        });
    }
}

export function makePinIcon(label, bgColor, textColor = '#FFFFFF') {
    return L.divIcon({
        className: 'vcd-map-pin',
        html: `<div style="background:${bgColor};color:${textColor};border:2px solid #fff;padding:2px 6px;font-weight:900;font-size:11px;white-space:nowrap;box-shadow:0 2px 6px rgba(0,0,0,0.35);">${escapeHtml(label)}</div>`,
        iconSize: null,
        iconAnchor: [14, 14],
    });
}
