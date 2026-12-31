/* Phase 3 admin panel: reliability overview + per-service latency publishing
   opt-in (R3). Uses csrfFetch from csrf.js. */
(function () {
    var panel = document.getElementById('reliabilityAdmin');
    if (!panel) return;

    function render(data) {
        panel.innerHTML = '';
        var services = (data && data.services) || {};
        Object.keys(services).forEach(function (name) {
            var rel = services[name];
            var row = document.createElement('div');
            row.className = 'phase2-row reliability-admin-row';
            var label = document.createElement('span');
            var u30 = rel.uptime_30 && rel.uptime_30.uptime_pct;
            var u90 = rel.uptime_90 && rel.uptime_90.uptime_pct;
            label.textContent = name + ' — 30d: ' + (u30 != null ? u30 + '%' : '—') +
                ' · 90d: ' + (u90 != null ? u90 + '%' : '—');
            row.appendChild(label);
            if (rel.latency_svg) {
                var trend = document.createElement('span');
                trend.className = 'latency-trend';
                trend.innerHTML = rel.latency_svg;  // server-generated numeric SVG
                row.appendChild(trend);
            }
            if (rel.id != null) {
                var labelBox = document.createElement('label');
                labelBox.className = 'phase2-row-toggle';
                var box = document.createElement('input');
                box.type = 'checkbox';
                box.checked = !!rel.publish_latency;
                box.addEventListener('change', async function () {
                    try {
                        await csrfFetch('/api/items/' + encodeURIComponent(rel.id) +
                                         '/publish-latency', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ enabled: box.checked })
                        });
                        await refresh();
                    } catch (e) { box.checked = !box.checked; }
                });
                labelBox.appendChild(box);
                labelBox.appendChild(document.createTextNode(' publish latency'));
                row.appendChild(labelBox);
            }
            panel.appendChild(row);
        });
        if (!Object.keys(services).length) {
            panel.innerHTML = '<div class="empty-state">No services yet.</div>';
        }
    }

    async function refresh() {
        try {
            var res = await fetch('/api/uptime');
            if (!res.ok) return;
            render(await res.json());
        } catch (e) { /* leave panel as-is */ }
    }

    refresh();
})();
