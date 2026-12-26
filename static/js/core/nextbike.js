/**
 * Toggleable Nextbike MarkerCluster layer for Team & Admin maps.
 */
import { apiJson, escapeHtml, showToast } from './api.js';

export class NextbikeLayer {
    constructor(map) {
        this.map = map;
        this.enabled = false;
        this.cluster = typeof L.markerClusterGroup === 'function'
            ? L.markerClusterGroup({ chunkedLoading: true })
            : L.layerGroup();
        this.timer = null;
    }

    async toggle() {
        this.enabled = !this.enabled;
        if (this.enabled) {
            this.map.addLayer(this.cluster);
            await this.refresh();
            this.timer = setInterval(() => this.refresh(), 35000);
        } else {
            if (this.timer) clearInterval(this.timer);
            this.timer = null;
            this.map.removeLayer(this.cluster);
        }
        return this.enabled;
    }

    async refresh() {
        if (!this.enabled) return;
        try {
            const data = await apiJson('/api/nextbike/live');
            this.cluster.clearLayers();
            (data.stations || []).forEach((st) => {
                const m = L.circleMarker([st.lat, st.lon], {
                    radius: 7,
                    color: '#049EAB',
                    fillColor: '#049EAB',
                    fillOpacity: 0.85,
                    weight: 2,
                });
                m.bindPopup(`<b>Nextbike Station: ${escapeHtml(st.name)}</b><br>Verfügbare Räder: ${st.bikes} / Plätze: ${st.bike_racks}`);
                this.cluster.addLayer(m);
            });
            (data.free_bikes || []).forEach((fb) => {
                const m = L.circleMarker([fb.lat, fb.lon], {
                    radius: 5,
                    color: '#AEC905',
                    fillColor: '#AEC905',
                    fillOpacity: 0.9,
                    weight: 2,
                });
                m.bindPopup(`<b>Nextbike Free-Bike</b><br>${escapeHtml(fb.name)}`);
                this.cluster.addLayer(m);
            });
        } catch (err) {
            showToast(`Nextbike-Layer Fehler: ${err.message}`, true);
        }
    }
}
