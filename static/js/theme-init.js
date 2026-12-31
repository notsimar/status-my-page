/* Apply the saved theme before first paint so there is no dark→light flash.
   Dark is the default; 'light' is only set by an explicit user choice.
   External (not inline) so it runs under the app's `script-src 'self'` CSP;
   the theme toggle itself lives in app.js. */
(function () {
    try {
        var saved = localStorage.getItem('theme');
        if (saved === 'light') document.documentElement.setAttribute('data-theme', 'light');
        else if (saved === 'dark') document.documentElement.removeAttribute('data-theme');
    } catch (e) { /* localStorage unavailable (private mode) — stay dark */ }
})();
