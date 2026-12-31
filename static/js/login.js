/* Login page script for admin-only dashboards (P7). External script so it
   runs under the app's `script-src 'self'` CSP. */
(function () {
    var form = document.getElementById('loginForm');
    if (!form) return;
    form.addEventListener('submit', async function (e) {
        e.preventDefault();
        var err = document.getElementById('loginError');
        var user = document.getElementById('userInput').value;
        var pass = document.getElementById('passInput').value;
        if (err) err.classList.add('hidden');
        try {
            var res = await fetch('/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ user: user, pass: pass })
            });
            var data = await res.json().catch(function () { return {}; });
            if (res.ok) {
                window.location.reload();
                return;
            }
            if (err) {
                err.textContent = data.error || 'Invalid credentials';
                err.classList.remove('hidden');
            }
        } catch (ex) {
            if (err) {
                err.textContent = 'Login failed';
                err.classList.remove('hidden');
            }
        }
    });
})();
