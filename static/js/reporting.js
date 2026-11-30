(() => {
    function updateOptions(select, permits) {
        if (!select) return;
        for (const option of select.options) {
            option.hidden = option.disabled = !permits(option);
            if (option.disabled) option.selected = false;
        }
        if (!select.multiple && select.selectedIndex < 0) {
            select.selectedIndex = [...select.options].findIndex((option) => !option.disabled);
        }
    }

    function updateReport(form, changed) {
        const custom = form.elements.preset.value === 'custom';
        for (const label of form.querySelectorAll('[data-report-date]')) {
            label.hidden = !custom;
            label.querySelector('input').disabled = !custom;
        }
        const scope = form.elements.scope;
        const team = form.querySelector('[data-report-team]');
        const employee = form.querySelector('[data-report-employee]');
        if (!team || !employee) return;
        const unapplied = team.value !== team.dataset.appliedTeam;
        if (changed === team && unapplied) {
            employee.value = '';
            if (scope.value === 'employee') scope.value = team.value ? 'team' : '';
        }
        team.disabled = ['company', 'personal'].includes(scope.value);
        employee.disabled = team.disabled || scope.value === 'team' || unapplied;
        form.querySelector('[data-report-team-help]').hidden = !unapplied || team.disabled;
    }

    function updateKpi(form) {
        const kind = form.querySelector('[data-kpi-kind]')?.value || form.dataset.fixedKind;
        updateOptions(form.querySelector('[data-kpi-recipients]'), (option) => option.dataset.kind === kind);
        const automatic = form.querySelector('[data-kpi-measurement]').value === 'automatic';
        const metric = form.querySelector('[data-kpi-metric]');
        const unit = form.querySelector('[data-kpi-unit]');
        const comparison = form.querySelector('[data-kpi-comparison]');
        metric.closest('[data-kpi-automatic]').hidden = !automatic;
        metric.disabled = !automatic;
        metric.required = automatic;
        updateOptions(metric, (option) => !option.value ||
            option.dataset.scopes.split(' ').includes(kind === 'team' ? 'team' : 'employee'));
        const option = automatic ? metric.selectedOptions[0] : null;
        const expectedUnit = option?.dataset.unit;
        updateOptions(unit, (choice) => !expectedUnit || choice.value === expectedUnit);
        if (expectedUnit) unit.value = expectedUnit;
        updateOptions(comparison, (choice) => !option?.dataset.comparisons ||
            option.dataset.comparisons.split(' ').includes(choice.value));
        form.querySelector('#metric-definition').textContent = option?.dataset.definition || '';
        const custom = form.querySelector('[data-kpi-custom]');
        if (custom) {
            const show = form.querySelector('[data-kpi-period]').value === 'custom';
            custom.hidden = !show;
            custom.querySelector('input').disabled = !show;
        }
    }

    function updateRecipientFilter(form, changed) {
        const kind = form.querySelector('[data-kpi-filter-kind]');
        const recipient = form.querySelector('[data-kpi-filter-recipient]');
        if (changed === kind) recipient.value = '';
        updateOptions(recipient, (option) => !option.value || option.dataset.kind === kind.value);
    }

    function prepare(root) {
        root.querySelectorAll('[data-report-filters]').forEach((form) => updateReport(form));
        root.querySelectorAll('[data-kpi-form]').forEach(updateKpi);
        root.querySelectorAll('[data-kpi-filter]').forEach((form) => updateRecipientFilter(form));
    }

    prepare(document);
    document.addEventListener('workspace:refresh', (event) => prepare(event.target));
    document.addEventListener('change', (event) => {
        const form = event.target.form;
        if (form?.matches('[data-report-filters]')) updateReport(form, event.target);
        if (form?.matches('[data-kpi-form]')) updateKpi(form);
        if (form?.matches('[data-kpi-filter]')) updateRecipientFilter(form, event.target);
    });
})();
