/**
 * Accessible VCD Accordion persistence via localStorage so sync/polling never collapses open panels.
 */
export function initAccordions(viewKey, rootEl = document) {
    const storageKey = `catchme_acc_${viewKey}`;
    let saved = {};
    try {
        saved = JSON.parse(localStorage.getItem(storageKey) || '{}');
    } catch (_) {
        saved = {};
    }

    const detailsList = rootEl.querySelectorAll('details.vcd-accordion[data-acc-key]');
    detailsList.forEach((el) => {
        const key = el.getAttribute('data-acc-key');
        if (Object.prototype.hasOwnProperty.call(saved, key)) {
            el.open = Boolean(saved[key]);
        }
        if (!el.dataset.accBound) {
            el.dataset.accBound = '1';
            el.addEventListener('toggle', () => {
                try {
                    const current = JSON.parse(localStorage.getItem(storageKey) || '{}');
                    current[key] = el.open;
                    localStorage.setItem(storageKey, JSON.stringify(current));
                } catch (_) {}
            });
        }
    });
}
