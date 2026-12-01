const browse = document.querySelector('[data-browse]');

if (browse) {
    const controls = browse.querySelector('[data-catalog-controls]');

    if (controls) {
        const input = controls.querySelector('[data-catalog-search]');
        const filters = [...controls.querySelectorAll('[data-catalog-filter]')];
        const cards = [...browse.querySelectorAll('[data-catalog-card]')];
        const connectedSection = document.querySelector('[data-connected-section]');
        const connectedCards = [...(connectedSection?.querySelectorAll('[data-connected-card]') ?? [])];
        const resultCount = browse.querySelector('[data-catalog-count]');
        const connectedCount = connectedSection?.querySelector('[data-connected-count]');
        const empty = browse.querySelector('[data-catalog-empty]');
        let category = '';

        const update = () => {
            const terms = input.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
            const filtering = Boolean(category || terms.length);
            const matches = (card) => {
                const contents = card.dataset.search.toLocaleLowerCase();
                return (!category || category === card.dataset.category)
                    && terms.every((term) => contents.includes(term));
            };

            let available = 0;
            let connected = 0;

            for (const card of cards) {
                card.hidden = !matches(card);
                available += Number(!card.hidden);
            }
            for (const card of connectedCards) {
                card.hidden = !matches(card);
                connected += Number(!card.hidden);
            }
            if (connectedSection) {
                connectedSection.hidden = connected === 0;
                connectedCount.textContent = connected;
            }
            resultCount.textContent = filtering ? `${available + connected} found` : `${available} available`;
            empty.hidden = available > 0;
            const noAvailable = connected ? 'No new apps match this search.' : 'No apps match your search.';
            empty.textContent = filtering ? noAvailable : 'All catalog apps are connected.';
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
}
