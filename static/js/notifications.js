// ── Webhook & Email Alerts UI ─────────────────────────────────────
// Admin: configure a generic webhook and an SMTP relay for per-change
// alerts (GET/POST /api/notifications, POST /api/notifications/test).
// Depends on csrfFetch() from csrf.js.
//
// The relay password is write-only: the server never returns it, so the
// field stays blank and is only sent when the user types a new value.

(function () {
    const panel = document.getElementById('notifyAdmin');
    if (!panel) return;

    const el = (id) => document.getElementById(id);

    const webhookEnabled = el('notifyWebhookEnabled');
    const webhookState = el('notifyWebhookState');
    const webhookUrl = el('notifyWebhookUrl');
    const webhookInput = el('notifyWebhookInput');
    const webhookSecret = el('notifyWebhookSecret');

    const emailEnabled = el('notifyEmailEnabled');
    const emailState = el('notifyEmailState');
    const relayHost = el('notifyRelayHost');
    const relayPort = el('notifyRelayPort');
    const relaySecurity = el('notifyRelaySecurity');
    const relayUser = el('notifyRelayUser');
    const relayPass = el('notifyRelayPass');
    const relayFrom = el('notifyRelayFrom');
    const recipients = el('notifyRecipients');

    const saveBtn = el('notifySave');
    const testBtn = el('notifySendTest');
    const resultEl = el('notifyResult');

    function isAdmin() {
        return document.body.classList.contains('admin');
    }

    function setResult(text, isError) {
        if (!resultEl) return;
        resultEl.textContent = text || '';
        resultEl.style.color = isError ? 'var(--red)' : '';
    }

    function focused(node) {
        return node && document.activeElement === node;
    }

    function applyState(data) {
        if (!data) return;
        const wh = data.webhook || {};
        const em = data.email || {};
        const relay = em.relay || {};

        if (webhookEnabled) {
            webhookEnabled.disabled = !isAdmin();
            webhookEnabled.checked = !!wh.enabled;
        }
        if (webhookState) {
            webhookState.textContent = !wh.configured ? 'No URL'
                : (wh.enabled ? 'Enabled' : 'Disabled');
        }
        if (webhookUrl) webhookUrl.textContent = wh.url_masked || 'no webhook';
        if (webhookSecret) {
            webhookSecret.placeholder = wh.has_secret
                ? 'secret set — blank keeps it' : 'optional HMAC-SHA256 key';
        }

        if (emailEnabled) {
            emailEnabled.disabled = !isAdmin();
            emailEnabled.checked = !!em.enabled;
        }
        if (emailState) {
            emailState.textContent = !em.configured ? 'No relay'
                : (em.enabled ? 'Enabled' : 'Disabled');
        }
        if (!focused(relayHost)) relayHost.value = relay.host || '';
        if (!focused(relayPort)) relayPort.value = relay.port || '';
        if (!focused(relaySecurity)) relaySecurity.value = relay.security || 'starttls';
        if (!focused(relayUser)) relayUser.value = relay.username || '';
        if (!focused(relayFrom)) relayFrom.value = relay.from_addr || '';
        if (!focused(recipients)) recipients.value = (em.recipients || []).join(', ');
        if (relayPass) {
            relayPass.placeholder = relay.has_password
                ? 'password set — blank keeps it' : 'no password';
        }
    }

    async function loadStatus() {
        try {
            const res = await fetch('/api/notifications');
            if (!res.ok) return;
            applyState(await res.json());
        } catch (_) { /* endpoint unavailable — leave defaults */ }
    }

    async function post(url, body) {
        const res = await csrfFetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        return data;
    }

    async function toggleChannel(channel, checkbox, stateEl) {
        const target = checkbox.checked;
        checkbox.disabled = true;
        if (stateEl) stateEl.textContent = 'Saving…';
        try {
            await post('/api/notifications', { [channel]: { enabled: target } });
            setResult('');
        } catch (err) {
            checkbox.checked = !target;
            setResult('Error: ' + err.message, true);
        } finally {
            checkbox.disabled = false;
            loadStatus();
        }
    }

    function collect() {
        const wh = {};
        if (webhookInput && webhookInput.value.trim()) {
            wh.url = webhookInput.value.trim();
        }
        if (webhookSecret && webhookSecret.value) {
            wh.secret = webhookSecret.value;
        }

        const em = { relay: {} };
        em.relay.host = relayHost.value.trim();
        em.relay.port = relayPort.value.trim();
        em.relay.security = relaySecurity.value;
        em.relay.username = relayUser.value.trim();
        em.relay.from_addr = relayFrom.value.trim();
        if (relayPass && relayPass.value) em.relay.password = relayPass.value;
        em.recipients = recipients.value.trim();

        return { webhook: wh, email: em };
    }

    async function save() {
        if (!saveBtn) return;
        const orig = saveBtn.textContent;
        saveBtn.disabled = true;
        saveBtn.textContent = 'Saving…';
        setResult('');
        try {
            const data = await post('/api/notifications', collect());
            // Clear the write-only fields that were just persisted.
            if (webhookInput) webhookInput.value = '';
            if (webhookSecret) webhookSecret.value = '';
            if (relayPass) relayPass.value = '';
            applyState(data);
            setResult('Saved');
        } catch (err) {
            setResult('Error: ' + err.message, true);
        } finally {
            saveBtn.disabled = false;
            saveBtn.textContent = orig;
        }
    }

    async function sendTest() {
        if (!testBtn) return;
        const orig = testBtn.textContent;
        testBtn.disabled = true;
        testBtn.textContent = 'Sending…';
        setResult('');
        try {
            const data = await post('/api/notifications/test');
            const parts = [];
            const results = data.results || {};
            Object.keys(results).forEach((ch) => {
                const r = results[ch];
                if (ch === 'skipped') { parts.push(r); return; }
                parts.push(`${ch}: ${r.ok ? 'ok' : 'failed — ' + (r.error || '?')}`);
            });
            setResult(parts.join(' · ') || 'no channel enabled',
                      parts.some((p) => p.includes('failed')));
        } catch (err) {
            setResult('Error: ' + err.message, true);
        } finally {
            testBtn.disabled = false;
            testBtn.textContent = orig;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        loadStatus();
        if (!isAdmin()) return;
        if (webhookEnabled) {
            webhookEnabled.addEventListener('change',
                () => toggleChannel('webhook', webhookEnabled, webhookState));
        }
        if (emailEnabled) {
            emailEnabled.addEventListener('change',
                () => toggleChannel('email', emailEnabled, emailState));
        }
        if (saveBtn) saveBtn.addEventListener('click', save);
        if (testBtn) testBtn.addEventListener('click', sendTest);
        [webhookInput, relayHost, relayFrom, recipients].forEach((node) => {
            if (!node) return;
            node.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') { e.preventDefault(); save(); }
            });
        });
    });

    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) loadStatus();
    });
})();
