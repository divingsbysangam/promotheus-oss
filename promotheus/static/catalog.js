const browse = document.querySelector('[data-browse]');
const controls = browse?.querySelector('[data-catalog-controls]');

if (controls) {
    const input = controls.querySelector('[data-catalog-search]');
    const filters = [...controls.querySelectorAll('[data-catalog-filter]')];
    const cards = [...browse.querySelectorAll('[data-catalog-card]')];
    const customSection = browse.querySelector('[data-custom-section]');
    const empty = browse.querySelector('[data-catalog-empty]');
    let category = '';

    const update = () => {
        const terms = input.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
        const filtering = Boolean(category || terms.length);
        for (const card of cards) {
            const contents = card.dataset.search.toLocaleLowerCase();
            card.hidden = Boolean(category && category !== card.dataset.category)
                || !terms.every((term) => contents.includes(term));
        }
        customSection.hidden = filtering && !customSection.querySelector('[data-catalog-card]:not([hidden])');
        empty.hidden = !filtering || cards.some((card) => !card.hidden);
    };

    input.addEventListener('input', update);
    for (const button of filters) {
        button.addEventListener('click', () => {
            category = button.dataset.catalogFilter;
            for (const filter of filters) filter.setAttribute('aria-pressed', String(filter === button));
            update();
        });
    }
    controls.hidden = false;
    update();
}
