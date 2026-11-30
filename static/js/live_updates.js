(() => {
    const menu = document.querySelector('[data-notification-menu]');
    if (!menu) return;
    const panel = menu.querySelector('[data-bell-panel]');
    const badge = menu.querySelector('[data-unread-badge]');
    let content = document.querySelector('[data-live-content]');
    const status = document.querySelector('[data-live-status]');
    const interval = 10000;
    const statisticsInterval = 30000;
    let nextStatistics = Date.now() + statisticsInterval;
    let delay = interval;
    let timer;
    let controller;
    let stopped = false;
    let pendingBell = null;
    let pendingContent = null;

    function controlValues() {
        return JSON.stringify(Array.from(
            content?.querySelectorAll('input:not([type="hidden"]), textarea, select') ?? [],
            (field) => {
                if (field.type === 'checkbox' || field.type === 'radio') return field.checked;
                if (field instanceof HTMLSelectElement) return [...field.options].map((option) => option.selected);
                return field.value;
            }
        ));
    }

    let baseline = controlValues();

    function badgeCount(count) {
        badge.hidden = count === 0;
        badge.textContent = count > 99 ? '99+' : count;
        menu.querySelector('summary').setAttribute('aria-label', count ? crmText('Notifications, {count} unread').replace('{count}', String(count)) : crmText('Notifications'));
    }

    function signature(node) {
        return node.innerHTML.replace(/(name="csrf_token" value=")[^"]+/g, '$1');
    }

    function refreshBell() {
        if (!pendingBell) return;
        if (signature(panel) !== signature(pendingBell)) {
            const scroll = panel.querySelector('.notification-list')?.scrollTop ?? 0;
            const focused = panel.contains(document.activeElement) ? document.activeElement : null;
            const focusedForm = focused?.closest('form');
            const href = focused?.getAttribute('href');
            panel.replaceChildren(...pendingBell.childNodes);
            const list = panel.querySelector('.notification-list');
            if (list) list.scrollTop = scroll;
            if (focused) {
                const replacement = [...panel.querySelectorAll('button, a')].find((element) =>
                    focusedForm ? element.closest('form')?.action === focusedForm.action &&
                        element.textContent === focused.textContent : href && element.getAttribute('href') === href
                );
                (replacement || menu.querySelector('summary')).focus({preventScroll: true});
            }
        }
        pendingBell = null;
    }

    function notice(message, link, label) {
        const notice = document.createElement('p');
        notice.setAttribute('role', 'status');
        notice.textContent = message + ' ';
        const action = document.createElement('a');
        action.href = link;
        action.textContent = label;
        notice.append(action);
        return notice;
    }

    function stop(message = crmText('Your session ended.')) {
        stopped = true;
        clearTimeout(timer);
        controller?.abort();
        pendingBell = pendingContent = null;
        panel.replaceChildren();
        badgeCount(0);
        content = null;
        document.title = crmText('Sign in · Revy AI CRM');
        document.body.replaceChildren(notice(message, menu.dataset.login, crmText('Sign in')));
    }

    function revokeWorkspace() {
        pendingContent = null;
        content = null;
        document.querySelector('#main-content').replaceChildren(notice(
            crmText('This workspace or record is no longer available to your account.'),
            menu.dataset.home, crmText('Return to workspace')
        ));
    }

    function applyPending() {
        if (!content || !pendingContent || stopped) return;
        if (signature(content) === signature(pendingContent)) {
            content.dataset.workspaceGrant = pendingContent.dataset.workspaceGrant;
            pendingContent = null;
            status.hidden = true;
            return;
        }
        if (baseline !== controlValues() || content.contains(document.activeElement) ||
                content.querySelector('dialog[open], details[open]')) {
            status.textContent = crmText('Updates available. Restore or save changes and finish interacting to refresh.');
            status.hidden = false;
            return;
        }
        const scrollSelector = '.table-wrap, .calendar-scroll, .conversation-list';
        const offsets = Array.from(content.querySelectorAll(scrollSelector), (element) => [element.scrollLeft, element.scrollTop]);
        const {scrollX, scrollY} = window;
        content.replaceChildren(...pendingContent.childNodes);
        content.dataset.workspaceGrant = pendingContent.dataset.workspaceGrant;
        pendingContent = null;
        content.querySelectorAll(scrollSelector).forEach((element, index) => {
            if (offsets[index]) element.scrollTo(...offsets[index]);
        });
        window.scrollTo(scrollX, scrollY);
        content.dispatchEvent(new Event('workspace:refresh', {bubbles: true}));
        baseline = controlValues();
        status.hidden = true;
    }

    async function poll() {
        if (stopped || document.hidden || controller) return;
        controller = new AbortController();
        const options = {cache: 'no-store', signal: controller.signal};
        const stale = () => stopped || options.signal.aborted;
        const timeout = setTimeout(() => controller?.abort(), 15000);
        try {
            const due = await fetch(menu.dataset.due, {
                ...options, method: 'POST', headers: {'X-CSRFToken': menu.dataset.csrf},
            });
            if (stale()) return;
            if (due.redirected || due.status === 401) return stop();
            const updates = await fetch(menu.dataset.updates, options);
            if (stale()) return;
            if (updates.redirected || updates.status === 401) return stop();
            if (!updates.ok) throw new Error('Updates unavailable');
            const data = await updates.json();
            if (stale()) return;
            menu.dataset.csrf = data.csrf;
            document.querySelectorAll('input[name="csrf_token"]').forEach((field) => { field.value = data.csrf; });
            pendingBell = document.createElement('div');
            pendingBell.innerHTML = data.bell;
            badgeCount(Number(pendingBell.querySelector('[data-unread-count]').dataset.unreadCount));
            refreshBell();
            if (content && (!content.hasAttribute('data-statistics') || Date.now() >= nextStatistics)) {
                const response = await fetch(window.location.href, {...options, headers: {
                    'X-CRM-Fragment': '1', 'X-CRM-Grant': content.dataset.workspaceGrant,
                }});
                if (stale()) return;
                nextStatistics = Date.now() + statisticsInterval;
                if (response.redirected || response.status === 401) return stop();
                if (response.status === 403 || response.status === 404) {
                    revokeWorkspace();
                } else if (response.ok && response.status !== 204) {
                    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
                    if (stale()) return;
                    pendingContent = doc.querySelector('[data-live-content]');
                    applyPending();
                } else if (response.status === 204) {
                    pendingContent = null;
                    status.textContent = crmText('Updates available. Open this view again to refresh.');
                    status.hidden = false;
                } else if (!response.ok) {
                    throw new Error('Workspace refresh unavailable');
                }
            }
            delay = due.ok || due.status === 400 ? interval : Math.min(delay * 2, 60000);
        } catch {
            if (!document.hidden) delay = Math.min(delay * 2, 60000);
        } finally {
            clearTimeout(timeout);
            controller = null;
            if (!stopped && !document.hidden) timer = setTimeout(poll, delay);
        }
    }

    badgeCount(Number(panel.querySelector('[data-unread-count]').dataset.unreadCount));
    for (const event of ['input', 'change', 'reset', 'focusout', 'toggle']) {
        content?.addEventListener(event, () => setTimeout(applyPending), true);
    }
    menu.addEventListener('toggle', refreshBell);
    menu.addEventListener('focusout', () => setTimeout(refreshBell));
    document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (document.hidden) controller?.abort();
        else {
            nextStatistics = 0;
            if (!controller) poll();
        }
    });
    window.addEventListener('online', () => {
        clearTimeout(timer);
        nextStatistics = 0;
        poll();
    });
    window.addEventListener('pagehide', (event) => {
        clearTimeout(timer);
        controller?.abort();
        if (event.persisted) stop('Checking your session.');
    });
    window.addEventListener('pageshow', async (event) => {
        if (!event.persisted) return;
        try {
            const response = await fetch(menu.dataset.updates, {cache: 'no-store', signal: AbortSignal.timeout(10000)});
            if (response.ok && !response.redirected) window.location.reload();
            else if (response.redirected || response.status === 401) stop();
        } catch {
            // Keep the safe sign-in link until the browser can reach the workspace.
        }
    });
    poll();
})();
