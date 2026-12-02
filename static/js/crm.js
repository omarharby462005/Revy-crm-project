const crmTranslations = JSON.parse(document.querySelector('#crm-language')?.textContent || '{}');
const crmText = (message) => crmTranslations[message] || message;
const root = document.documentElement;
const sidebarToggle = document.querySelector('#sidebar-toggle');
const organizationDialog = document.querySelector('[data-organization-dialog]');

function bindWorkspaceControls(container) {
    const calendarTeam = container.querySelector('#calendar-team');
    const calendarEmployee = container.querySelector('#calendar-employee');
    if (calendarTeam && calendarEmployee) {
        const appliedTeam = calendarTeam.value;
        calendarTeam.addEventListener('change', () => {
            calendarEmployee.value = '';
            calendarEmployee.disabled = calendarTeam.value !== appliedTeam;
        });
    }

    const actionType = container.querySelector('#booking-type');
    const actionMode = container.querySelector('#action-mode');
    if (actionType && actionMode) {
        const classification = container.querySelector('#classification');
        const outcome = container.querySelector('#recorded-outcome');
        const classifications = {message: ['whatsapp', 'messenger'], other: ['demo']};
        const sync = () => {
            const choices = classifications[actionType.value] || [];
            for (const option of classification.options) {
                option.disabled = Boolean(option.value && !choices.includes(option.value));
                option.hidden = option.disabled;
            }
            if (classification.selectedOptions[0]?.disabled) classification.value = '';
            classification.disabled = choices.length === 0;
            classification.closest('.field').hidden = classification.disabled;
            outcome.disabled = actionMode.value !== 'recorded';
            outcome.closest('.field').hidden = outcome.disabled;
        };
        actionType.addEventListener('change', sync);
        actionMode.addEventListener('change', sync);
        sync();
    }

    for (const form of container.querySelectorAll('[data-ownership]')) {
        const team = form.querySelector('[data-team-picker]');
        const owner = form.querySelector('[data-owner-picker]');
        if (!team || !owner) continue;
        const sync = () => {
            for (const option of owner.options) {
                option.disabled = Boolean(option.value && option.dataset.team !== team.value);
                option.hidden = option.disabled;
            }
            if (owner.selectedOptions[0]?.disabled) owner.value = '';
        };
        team.addEventListener('change', sync);
        sync();
    }

    const bulk = container.querySelector('#bulk-leads');
    if (bulk) {
        const selectAll = bulk.querySelector('[data-select-all]');
        const submit = bulk.querySelector('[data-bulk-submit]');
        const team = bulk.querySelector('[data-team-picker]');
        const assign = bulk.elements.action.value === 'assign';
        const rows = [...bulk.elements].filter((field) => field.name === 'lead_id');
        const sync = () => {
            for (const row of rows) {
                row.disabled = Boolean(team && (!team.value || (assign && row.dataset.team !== team.value)));
                if (row.disabled) row.checked = false;
            }
            const eligible = rows.filter((row) => !row.disabled);
            const selected = eligible.filter((row) => row.checked).length;
            selectAll.disabled = eligible.length === 0;
            selectAll.checked = selected > 0 && selected === eligible.length;
            selectAll.indeterminate = selected > 0 && selected < eligible.length;
            submit.disabled = selected === 0;
        };
        selectAll.addEventListener('change', () => {
            for (const row of rows) {
                if (!row.disabled) row.checked = selectAll.checked;
            }
            sync();
        });
        team?.addEventListener('change', sync);
        rows.forEach((row) => row.addEventListener('change', sync));
        sync();
    }
}

bindWorkspaceControls(document);
document.addEventListener('workspace:refresh', (event) => bindWorkspaceControls(event.target));

document.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-copy-phone]');
    if (!button) return;
    const feedback = document.querySelector('[data-copy-feedback]');
    if (!feedback) return;
    try {
        await navigator.clipboard.writeText(button.dataset.copyPhone);
        button.textContent = crmText('Copied');
        feedback.textContent = crmText('Phone number copied.');
    } catch {
        feedback.textContent = crmText('Copy unavailable. Select the phone number to copy it.');
        button.textContent = crmText('Copy unavailable');
    }
});

if (organizationDialog && typeof organizationDialog.showModal === 'function') {
    organizationDialog.removeAttribute('open');
    organizationDialog.showModal();
    organizationDialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        window.location.assign(organizationDialog.dataset.returnTo);
    });
}

if (sidebarToggle) {
    const narrow = matchMedia('(max-width: 760px)');
    const shell = document.querySelector('.app-main');
    const sidebar = document.querySelector('#sidebar');

    function syncSidebar() {
        const mobileOpen = narrow.matches && root.dataset.mobileNav === 'open';
        shell.inert = mobileOpen;
        sidebarToggle.setAttribute('aria-expanded', String(
            narrow.matches ? mobileOpen : root.dataset.sidebar !== 'compact'
        ));
    }

    function closeMobileNavigation() {
        if (root.dataset.mobileNav !== 'open') return;
        delete root.dataset.mobileNav;
        syncSidebar();
        sidebarToggle.focus();
    }

    sidebarToggle.addEventListener('click', () => {
        if (narrow.matches) {
            root.dataset.mobileNav = 'open';
            syncSidebar();
            sidebar.querySelector('[data-sidebar-close]').focus();
            return;
        }

        const compact = root.dataset.sidebar !== 'compact';
        root.dataset.sidebar = compact ? 'compact' : 'expanded';
        try {
            localStorage.setItem('revy-sidebar', root.dataset.sidebar);
        } catch {
            // Retain the setting for the current page.
        }
        syncSidebar();
    });

    document.querySelectorAll('[data-sidebar-close]').forEach((button) => {
        button.addEventListener('click', closeMobileNavigation);
    });
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') closeMobileNavigation();
    });
    narrow.addEventListener('change', () => {
        delete root.dataset.mobileNav;
        syncSidebar();
    });
    syncSidebar();
}

const popovers = [...document.querySelectorAll('details.popover')];
document.addEventListener('click', (event) => {
    for (const popover of popovers) {
        if (popover.open && !popover.contains(event.target)) popover.open = false;
    }
    const trigger = event.target.closest('[data-dialog]');
    if (trigger) document.getElementById(trigger.dataset.dialog)?.showModal();
});
document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
    const active = popovers.find((popover) => popover.open && popover.contains(document.activeElement));
    if (active) {
        active.open = false;
        active.querySelector('summary').focus();
    }
});

for (const container of document.querySelectorAll('[data-tabs]')) {
    const tabs = [...container.querySelectorAll('[role="tab"]')];

    function selectTab(selected) {
        for (const tab of tabs) {
            const active = tab === selected;
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
            document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
        }
    }

    tabs.forEach((tab, index) => {
        tab.addEventListener('click', () => selectTab(tab));
        tab.addEventListener('keydown', (event) => {
            const steps = {ArrowRight: 1, ArrowLeft: -1};
            const step = steps[event.key];
            let next;
            if (step) next = tabs[(index + step + tabs.length) % tabs.length];
            else if (event.key === 'Home') next = tabs[0];
            else if (event.key === 'End') next = tabs.at(-1);
            else return;
            event.preventDefault();
            selectTab(next);
            next.focus();
        });
    });
}
