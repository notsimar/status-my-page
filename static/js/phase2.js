/* Phase 2 admin panel: incidents (C1), maintenance (C2), templates (C3),
   service groups (C4) and announcement distribution (C5).
   Uses csrfFetch from csrf.js; every mutation rotates the CSRF token. */
(function () {
    var panel = document.getElementById('incidentsAdmin');
    if (!panel) return;

    function el(id) { return document.getElementById(id); }
    function qs(sel, root) { return (root || document).querySelector(sel); }

    async function sendJson(url, method, body) {
        var res = await csrfFetch(url, {
            method: method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {})
        });
        var data = {};
        try { data = await res.json(); } catch (e) {}
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        return data;
    }

    function fillSelect(select, options, placeholder) {
        if (!select) return;
        var current = select.value;
        select.innerHTML = '';
        if (placeholder !== null) {
            var opt = document.createElement('option');
            opt.value = '';
            opt.textContent = placeholder || '';
            select.appendChild(opt);
        }
        options.forEach(function (o) {
            var option = document.createElement('option');
            option.value = String(o.value);
            option.textContent = o.label;
            select.appendChild(option);
        });
        if (current) select.value = current;
    }

    function renderList(target, rows, renderRow, emptyText) {
        if (!target) return;
        target.innerHTML = '';
        if (!rows.length) {
            var empty = document.createElement('div');
            empty.className = 'empty-state';
            empty.textContent = emptyText;
            target.appendChild(empty);
            return;
        }
        rows.forEach(function (row) {
            var node = document.createElement('div');
            node.className = 'phase2-row';
            var text = document.createElement('span');
            text.textContent = renderRow(row);
            node.appendChild(text);
            target.appendChild(node);
        });
    }

    var incidents = [];

    async function refreshIncidents() {
        try {
            var res = await fetch('/api/incidents');
            if (!res.ok) return;
            var data = await res.json();
            incidents = data.incidents || [];
        } catch (e) { return; }
        renderList(el('incidentAdminList'), incidents, function (i) {
            var upd = (i.updates || []).length;
            return '#' + i.id + ' [' + i.status + '] ' + i.title +
                ' — ' + i.affected_services.join(', ') + ' (' + upd + ' updates)';
        }, 'No incidents yet.');
        fillSelect(el('incidentUpdateTarget'),
            incidents.filter(function (i) { return i.status !== 'resolved'; })
                .map(function (i) { return { value: i.id, label: '#' + i.id + ' ' + i.title }; }),
            incidents.some(function (i) { return i.status !== 'resolved'; }) ? 'Select incident…' : 'No active incidents');
    }

    el('incidentCreateForm') && el('incidentCreateForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        try {
            await sendJson('/api/incidents', 'POST', {
                title: el('incidentTitle').value,
                status: el('incidentStatus').value,
                affected_services: el('incidentAffected').value,
                next_update_at: el('incidentNextUpdate').value
            });
            el('incidentCreateForm').reset();
            await refreshIncidents();
        } catch (err) { alert(err.message); }
    });

    el('incidentUpdateForm') && el('incidentUpdateForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        var id = el('incidentUpdateTarget').value;
        if (!id) return;
        var payload = { body: el('incidentUpdateBody').value };
        if (el('incidentUpdateStatus').value) payload.status = el('incidentUpdateStatus').value;
        try {
            await sendJson('/api/incidents/' + encodeURIComponent(id) + '/updates', 'POST', payload);
            el('incidentUpdateBody').value = '';
            await refreshIncidents();
        } catch (err) { alert(err.message); }
    });

    // C3: selecting a template only fills the update form; it publishes nothing.
    el('incidentUpdateTemplate') && el('incidentUpdateTemplate').addEventListener('change', function () {
        var select = el('incidentUpdateTemplate');
        var chosen = select.options[select.selectedIndex];
        if (chosen && chosen.value) {
            el('incidentUpdateBody').value = chosen.getAttribute('data-body') || '';
        }
    });

    async function refreshTemplates() {
        var templates = [];
        try {
            var res = await fetch('/api/templates');
            if (res.ok) templates = ((await res.json()).templates) || [];
        } catch (e) { return; }
        var select = el('incidentUpdateTemplate');
        if (select) {
            select.innerHTML = '<option value="">Template…</option>';
            templates.forEach(function (t) {
                var opt = document.createElement('option');
                opt.value = String(t.id);
                opt.textContent = t.name;
                opt.setAttribute('data-body', t.body);
                select.appendChild(opt);
            });
        }
        renderList(el('templateAdminList'), templates, function (t) {
            return t.name + ': ' + t.body;
        }, 'No templates yet.');
    }

    el('templateForm') && el('templateForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        try {
            await sendJson('/api/templates', 'POST', {
                name: el('templateName').value, body: el('templateBody').value
            });
            el('templateForm').reset();
            await refreshTemplates();
        } catch (err) { alert(err.message); }
    });

    async function refreshMaintenance() {
        var windows = [];
        try {
            var res = await fetch('/api/maintenance');
            if (res.ok) windows = ((await res.json()).windows) || [];
        } catch (e) { return; }
        renderList(el('maintenanceAdminList'), windows, function (w) {
            return '[' + w.state + '] ' + w.title + ' ' + w.starts_at + ' -> ' + w.ends_at;
        }, 'No maintenance windows.');
    }

    el('maintenanceForm') && el('maintenanceForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        try {
            await sendJson('/api/maintenance', 'POST', {
                title: el('maintenanceTitle').value,
                description: el('maintenanceDescription').value,
                starts_at: el('maintenanceStarts').value,
                ends_at: el('maintenanceEnds').value,
                affected_services: el('maintenanceAffected').value
            });
            el('maintenanceForm').reset();
            await refreshMaintenance();
        } catch (err) { alert(err.message); }
    });

    async function refreshGroups() {
        var data = {};
        try {
            var res = await fetch('/api/groups');
            if (res.ok) data = await res.json();
        } catch (e) { return; }
        var groups = data.groups || [];
        var items = data.items || [];
        renderList(el('groupAdminList'), groups, function (g) {
            return g.name + (g.owner ? ' — ' + g.owner : '') + (g.contact_url ? ' — ' + g.contact_url : '');
        }, 'No groups yet.');
        fillSelect(el('groupAssignGroup'),
            [{ value: '', label: '(none)' }].concat(groups.map(function (g) {
                return { value: g.name, label: g.name };
            })), null);
        fillSelect(el('groupAssignItem'),
            items.map(function (i) {
                return { value: i.id, label: i.name + (i.group_name ? ' [' + i.group_name + ']' : '') };
            }), items.length ? 'Select service…' : 'No services');
    }

    el('groupForm') && el('groupForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        try {
            await sendJson('/api/groups', 'POST', {
                name: el('groupName').value,
                owner: el('groupOwner').value,
                contact_url: el('groupContact').value
            });
            el('groupForm').reset();
            await refreshGroups();
        } catch (err) { alert(err.message); }
    });

    el('groupAssignForm') && el('groupAssignForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        var itemId = parseInt(el('groupAssignItem').value, 10);
        if (!itemId) return;
        try {
            await sendJson('/api/groups/assign', 'POST', {
                item_id: itemId, group_name: el('groupAssignGroup').value
            });
            await refreshGroups();
        } catch (err) { alert(err.message); }
    });

    async function refreshAnnouncements() {
        try {
            var res = await fetch('/api/announcements');
            if (!res.ok) return;
            var data = await res.json();
            el('announceEnabled').checked = !!data.enabled;
            el('announcePageUrl').value = data.page_url || '';
            el('announceEmail').value = (data.email_recipients || []).join(', ');
        } catch (e) {}
    }

    el('announcementForm') && el('announcementForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        var payload = {
            enabled: el('announceEnabled').checked,
            page_url: el('announcePageUrl').value,
            email_recipients: el('announceEmail').value
        };
        var hook = el('announceWebhook').value.trim();
        if (hook) payload.webhook_url = hook;
        try {
            await sendJson('/api/announcements', 'POST', payload);
            el('announceResult').textContent = 'Saved';
            el('announceWebhook').value = '';
            await refreshAnnouncements();
        } catch (err) { el('announceResult').textContent = err.message; }
    });

    refreshIncidents();
    refreshTemplates();
    refreshMaintenance();
    refreshGroups();
    refreshAnnouncements();
})();
