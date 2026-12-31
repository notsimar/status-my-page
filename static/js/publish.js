/* Publishing panel (Phase 1 P5): status, Preview, Publish now, Pause.
   Uses csrfFetch from csrf.js (CSRF token is single-use and rotates). */
(function () {
    var panel = document.getElementById('publishAdmin');
    if (!panel) return;
    var stateEl = document.getElementById('publishState');
    var destEl = document.getElementById('publishDest');
    var detailEl = document.getElementById('publishDetail');
    var resultEl = document.getElementById('publishResult');
    var previewBtn = document.getElementById('publishPreview');
    var nowBtn = document.getElementById('publishNow');
    var pausedBox = document.getElementById('publishPaused');

    function describe(s) {
        if (!s.enabled) return 'Disabled (set publishing.enabled in config.yaml)';
        if (s.paused) return 'Paused';
        if (!s.configured) return 'Not configured';
        if (s.consecutive_failures > 0) return 'Failing (' + s.consecutive_failures + ')';
        if (s.pending) return 'Pending publish';
        return 'Published';
    }

    function render(s) {
        if (stateEl) stateEl.textContent = describe(s);
        if (destEl) destEl.textContent = (s.destination && s.destination.target) || 'no destination';
        if (pausedBox) pausedBox.checked = !!s.paused;
        if (nowBtn) nowBtn.disabled = !s.configured;
        if (detailEl) {
            if (s.last_error) {
                detailEl.textContent = 'Last error: ' + s.last_error;
            } else if (s.last_success) {
                detailEl.textContent = 'Last success: ' + s.last_success;
            } else if (s.last_attempt) {
                detailEl.textContent = 'Last attempt: ' + s.last_attempt;
            } else {
                detailEl.textContent = 'Never published yet';
            }
        }
    }

    async function refresh() {
        try {
            var res = await fetch('/api/publish');
            if (!res.ok) return;
            render(await res.json());
        } catch (e) { /* panel stays as-is */ }
    }

    previewBtn && previewBtn.addEventListener('click', function () {
        window.open('/api/publish/preview', '_blank', 'noopener');
    });

    nowBtn && nowBtn.addEventListener('click', async function () {
        if (resultEl) resultEl.textContent = 'Publishing…';
        nowBtn.disabled = true;
        try {
            var res = await csrfFetch('/api/publish/now', { method: 'POST' });
            var data = await res.json();
            if (!res.ok) throw new Error(data.error || 'publish failed');
            var r = data.result || {};
            if (r.published) {
                if (resultEl) resultEl.textContent = 'Published (' + (r.bytes || 0) + ' bytes)';
            } else {
                if (resultEl) resultEl.textContent = 'Failed: ' + (r.error || r.reason || 'unknown');
            }
            await refresh();
        } catch (err) {
            if (resultEl) resultEl.textContent = 'Error: ' + err.message;
        } finally {
            nowBtn.disabled = false;
        }
    });

    pausedBox && pausedBox.addEventListener('change', async function () {
        var target = pausedBox.checked;
        try {
            var res = await csrfFetch('/api/publish/pause', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paused: target })
            });
            var data = await res.json();
            if (!res.ok) throw new Error(data.error || 'failed');
            if (resultEl) resultEl.textContent = target ? 'Paused' : 'Resumed';
            await refresh();
        } catch (err) {
            pausedBox.checked = !target;
            if (resultEl) resultEl.textContent = 'Error: ' + err.message;
        }
    });

    refresh();
    setInterval(refresh, 15000);
})();
