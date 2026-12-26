/**
 * Lightweight section-hash state helper so polling updates only changed UI regions.
 */
export class SectionDiff {
    constructor() {
        this.hashes = new Map();
    }

    hasChanged(sectionKey, value) {
        const serialized = JSON.stringify(value);
        if (this.hashes.get(sectionKey) === serialized) return false;
        this.hashes.set(sectionKey, serialized);
        return true;
    }
}
