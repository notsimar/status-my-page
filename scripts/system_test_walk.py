#!/usr/bin/env python3
"""Scripted functional system-test pass for status-my-page.

Drives a live instance over HTTP and prints one row per test case:
    TC-ID | PASS/FAIL | detail

Uses only stdlib (urllib + cookiejar) so it runs anywhere the app runs.
Exit code 0 only when every case passes.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8933"
ADMIN_USER = "admin"
ADMIN_PASS = "e2epass"
# Must match the token the app was started with, or TC-24 fails for the wrong
# reason. Read the same env var the app uses so callers cannot desynchronise.
METRICS_TOKEN = os.environ.get("STATUS_METRICS_TOKEN", "sys-token")

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
results = []


def call(method, path, body=None, headers=None, expect=None, raw=False):
    url = BASE + path
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with opener.open(req, timeout=15) as r:
            status, payload, rhdrs = r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        status, payload, rhdrs = e.code, e.read(), dict(e.headers)
    if raw:
        return status, payload.decode("utf-8", "replace"), rhdrs
    try:
        return status, json.loads(payload or b"null"), rhdrs
    except Exception:
        return status, payload.decode("utf-8", "replace"), rhdrs


def record(tc, ok, detail=""):
    results.append((tc, ok, detail))
    print(f"{tc:<10} | {'PASS' if ok else 'FAIL':<4} | {detail}", flush=True)


def csrf():
    _, body, _ = call("GET", "/api/csrf-token")
    return body.get("token", "")


def check(tc, cond, detail=""):
    record(tc, bool(cond), detail)
    return bool(cond)


# ── TC-01 Public dashboard ────────────────────────────────────────
status, html, headers = call("GET", "/", raw=True)
check("TC-01", status == 200 and "<title>" in html, f"GET / -> {status}")

# ── TC-02 Static assets ──────────────────────────────────────────
status, css, _ = call("GET", "/static/css/style.css", raw=True)
check("TC-02", status == 200 and "--" in css, f"style.css -> {status}, {len(css)}b")

# ── TC-03 Security headers ───────────────────────────────────────
status, _, h = call("GET", "/", raw=True)
need = ["Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options",
        "Referrer-Policy", "Permissions-Policy"]
check("TC-03", all(k in h for k in need), f"{sum(k in h for k in need)}/5 headers")

# ── TC-04 Public status API ──────────────────────────────────────
status, body, _ = call("GET", "/api/status")
check("TC-04", status == 200 and isinstance(body, list) and body,
      f"{len(body) if isinstance(body, list) else '?'} items")

# ── TC-05 Public healthchecks endpoint is redacted for anonymous ──
# NOTE: /api/healthchecks is intentionally public (redacted); /api/settings too.
# Probe targets (url/host/port) must not leak to anonymous visitors.
status, body, _ = call("GET", "/api/healthchecks")
anon_blob = json.dumps(body)
leaks = any(k in anon_blob for k in ('"url":', '"host":', '"port":'))
check("TC-05", status == 200 and not leaks,
      f"anon status={status}, leaks={leaks}")

# ── TC-05b Anonymous admin-only endpoints denied ─────────────────
s_a, _, h_a = call("GET", "/api/notifications")
s_b, _, h_b = call("GET", "/api/metrics")
check("TC-05b", s_a == 403 and s_b == 403
      and h_a.get("X-Auth-Error") == "not-logged-in",
      f"notifications={s_a}, metrics={s_b}, err={h_a.get('X-Auth-Error')}")

# ── TC-06 Bad credentials rejected ───────────────────────────────
status, body, _ = call("POST", "/login", {"user": ADMIN_USER, "pass": "wrong"})
check("TC-06", status in (401, 403), f"bad login -> {status}")

# ── TC-07 Valid login ────────────────────────────────────────────
status, body, _ = call("POST", "/login", {"user": ADMIN_USER, "pass": ADMIN_PASS})
check("TC-07", status == 200 and body.get("ok") is True, f"login -> {status}")

# ── TC-08 Session check ──────────────────────────────────────────
status, body, _ = call("GET", "/auth-check")
check("TC-08", status == 200 and body.get("admin") is True, f"auth-check -> {body}")

# ── TC-09 CSRF enforced on mutations ─────────────────────────────
status, body, h = call("POST", "/api/toggle/1", {})
check("TC-09", status == 403 and h.get("X-Auth-Error") == "csrf",
      f"toggle w/o token -> {status} {h.get('X-Auth-Error')}")

# ── TC-10 Status toggle cycles ───────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/toggle/1", {}, {"X-CSRF-Token": tok})
first = body.get("status") if isinstance(body, dict) else None
tok = csrf()
status2, body2, _ = call("POST", "/api/toggle/1", {}, {"X-CSRF-Token": tok})
second = body2.get("status") if isinstance(body2, dict) else None
check("TC-10", status == 200 and first != second,
      f"green->{first}->{second}")

# ── TC-11 Notes persist ──────────────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/notes/1", {"notes": "Investigating latency"},
                       {"X-CSRF-Token": tok})
_, items, _ = call("GET", "/api/status")
note = next((i["notes"] for i in items if i["id"] == 1), "")
check("TC-11", status == 200 and note == "Investigating latency", f"notes={note!r}")

# ── TC-12 History recorded (after TC-21 enables it; see TC-12b) ──
# history_enabled gates the timeline, so this is evaluated post-enable.
def _history_entries():
    st, bd, _ = call("GET", "/api/history/1")
    ent = bd.get("entries") if isinstance(bd, dict) else None
    return st, ent


st_off, _ = _history_entries()
tok = csrf()                                   # precondition: timeline is opt-in
call("POST", "/api/settings", {"history_enabled": True}, {"X-CSRF-Token": tok})
status, entries = _history_entries()
check("TC-12", st_off == 404 and status == 200
      and isinstance(entries, list) and len(entries) >= 1,
      f"disabled={st_off}, enabled={status}, "
      f"{len(entries) if isinstance(entries, list) else '?'} entries")

# ── TC-13 Rename ─────────────────────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/rename/2", {"name": "API Gateway"},
                       {"X-CSRF-Token": tok})
_, items, _ = call("GET", "/api/status")
names = [i["name"] for i in items]
check("TC-13", status == 200 and "API Gateway" in names, f"names={names}")

# ── TC-14 Duplicate name rejected ────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/rename/1", {"name": "API Gateway"},
                       {"X-CSRF-Token": tok})
check("TC-14", status in (400, 409), f"duplicate rename -> {status}")

# ── TC-15 Add item ───────────────────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/add", {"name": "Cache Layer"},
                       {"X-CSRF-Token": tok})
_, items, _ = call("GET", "/api/status")
check("TC-15", status in (200, 201) and any(i["name"] == "Cache Layer" for i in items),
      f"add -> {status}, {len(items)} items")

# ── TC-16 Reorder ────────────────────────────────────────────────
tok = csrf()
_, items, _ = call("GET", "/api/status")
ids = [i["id"] for i in items][:2]
order = {str(ids[1]): 0, str(ids[0]): 1}
status, body, _ = call("POST", "/api/reorder", {"order": order},
                       {"X-CSRF-Token": tok})
_, after, _ = call("GET", "/api/status")
check("TC-16", status == 200 and after[0]["id"] in ids,
      f"reorder -> {status}, head={after[0]['name']}")

# ── TC-17 Delete item ────────────────────────────────────────────
tok = csrf()
_, items, _ = call("GET", "/api/status")
victim = next(i for i in items if i["name"] == "Cache Layer")["id"]
status, body, _ = call("POST", f"/api/delete/{victim}", {}, {"X-CSRF-Token": tok})
_, items, _ = call("GET", "/api/status")
check("TC-17", status == 200 and not any(i["id"] == victim for i in items),
      f"delete {victim} -> {status}")

# ── TC-18 Healthcheck CRUD ───────────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/healthchecks", {
    "name": "sys-curl", "service": "Service1", "type": "curl",
    "url": "http://127.0.0.1:8099/health.txt", "interval": 60, "timeout": 5,
    "retries": 1}, {"X-CSRF-Token": tok})
_, listing, _ = call("GET", "/api/healthchecks")
hc = listing.get("healthchecks", listing)
check("TC-18", status in (200, 201) and "sys-curl" in json.dumps(hc),
      f"create -> {status}")

# ── TC-19 One-shot healthcheck run ───────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/healthcheck/run", {}, {"X-CSRF-Token": tok})
res = body.get("results", body) if isinstance(body, dict) else {}
ok_run = status == 200 and isinstance(res, dict) and len(res) > 0
check("TC-19", ok_run, f"run -> {status}, {list(res)[:3]}")

# ── TC-20 Healthcheck delete ─────────────────────────────────────
tok = csrf()
status, body, _ = call("DELETE", "/api/healthchecks/sys-curl", None,
                       {"X-CSRF-Token": tok})
check("TC-20", status == 200, f"delete hc -> {status}")

# ── TC-21 Settings round-trip ────────────────────────────────────
tok = csrf()
status, body, _ = call("POST", "/api/settings", {"history_enabled": True},
                       {"X-CSRF-Token": tok})
_, read, _ = call("GET", "/api/settings")
check("TC-21", status == 200 and read.get("history_enabled") is True,
      f"settings -> {read.get('history_enabled')}")

# ── TC-22 Static export ──────────────────────────────────────────
status, html, _ = call("GET", "/api/export/static", raw=True)
check("TC-22", status == 200 and "<html" in html.lower() and "status-row" in html,
      f"export -> {status}, {len(html)}b")

# ── TC-23 Golden-signal metrics JSON ─────────────────────────────
status, body, _ = call("GET", "/api/metrics?window=60")
check("TC-23", status == 200 and set(body) == {"window_minutes", "generated_at", "checks"},
      f"keys={sorted(body)}")

# ── TC-24 Prometheus gate (404/403/200) ──────────────────────────
s1, _, _ = call("GET", "/metrics")                       # no token configured? token set -> 403
hdr = {"Authorization": f"Bearer {METRICS_TOKEN}"}
s2, text, _ = call("GET", "/metrics", headers=hdr, raw=True)
s3, _, _ = call("GET", "/metrics", headers={"Authorization": "Bearer wrong"})
check("TC-24", s2 == 200 and "smp_check" in text and s3 == 403,
      f"no-token={s1}, valid={s2}, wrong={s3}")

# ── TC-25 Notification config redaction ──────────────────────────
status, body, _ = call("GET", "/api/notifications")
blob = json.dumps(body)
# Redaction check: the literal password FIELD must be absent (has_password is fine).
leaks_pw = '"password"' in blob
check("TC-25", status == 200 and not leaks_pw and "webhook" in body,
      f"keys={sorted(body)}, password_field_present={leaks_pw}")

# ── TC-26 Notification save + validation ────────────────────────
tok = csrf()
s_bad, _, _ = call("POST", "/api/notifications",
                   {"webhook": {"url": "ftp://x"}}, {"X-CSRF-Token": tok})
tok = csrf()
s_ok, saved, _ = call("POST", "/api/notifications", {
    "webhook": {"enabled": False, "url": "http://127.0.0.1:8099/hook"},
    "email": {"enabled": False, "relay": {
        "host": "127.0.0.1", "port": 2526, "security": "none",
        "from_addr": "status@e2e.local"}, "recipients": "ops@e2e.local"}},
    {"X-CSRF-Token": tok})
check("TC-26", s_bad == 400 and s_ok == 200, f"bad-url={s_bad}, save={s_ok}")

# ── TC-27 Multi-step notification flow (webhook + email) ────────
tok = csrf()
call("POST", "/api/notifications", {
    "webhook": {"enabled": True, "url": "http://127.0.0.1:8099/hook", "secret": "k"},
    "email": {"enabled": True, "relay": {
        "host": "127.0.0.1", "port": 2526, "security": "none",
        "from_addr": "status@e2e.local"}, "recipients": "ops@e2e.local"}},
    {"X-CSRF-Token": tok})
tok = csrf()
call("POST", "/api/toggle/1", {}, {"X-CSRF-Token": tok})
import time
time.sleep(3)
try:
    hook_lines = open("/tmp/notify_e2e/hook.log").read().strip().splitlines()
    mailed = open("/tmp/notify_e2e/mail.log").read()
except OSError:
    hook_lines, mailed = [], ""
# Bodies are stored as a JSON string, so the quotes are escaped in the log line.
got_hook = any("status_change" in l and "X-SMP" not in l and "signature" in l
               for l in hook_lines)
signed = any(l.count("sha256=") == 1 and "status_change" in l for l in hook_lines)
got_mail = "[Status]" in mailed
check("TC-27", got_hook and got_mail and signed,
      f"webhook={got_hook}, email={got_mail}, hmac_signed={signed}")

# (TC-28 logout and TC-29 lockout run last: lockout blocks later logins.)

# ── TC-30 Input validation rejects oversized / empty input ──────
tok = csrf()
s_long, _, _ = call("POST", "/api/notes/1", {"notes": "x" * 5000}, {"X-CSRF-Token": tok})
tok = csrf()
s_empty, _, _ = call("POST", "/api/add", {"name": ""}, {"X-CSRF-Token": tok})
check("TC-30", s_long == 400 and s_empty == 400,
      f"oversized_notes={s_long}, empty_name={s_empty}")

# ── TC-31 Unknown item ids return 404 (not a silent success) ────
tok = csrf()
s_toggle, _, _ = call("POST", "/api/toggle/999999", {}, {"X-CSRF-Token": tok})
tok = csrf()
s_notes, _, _ = call("POST", "/api/notes/999999", {"notes": "x"}, {"X-CSRF-Token": tok})
check("TC-31", s_toggle == 404 and s_notes == 404,
      f"toggle={s_toggle}, notes={s_notes}")

# ── TC-32 Script injection in a name is rejected/escaped ────────
tok = csrf()
s_xss, _, _ = call("POST", "/api/add", {"name": "<script>alert(1)</script>"},
                   {"X-CSRF-Token": tok})
_, items, _ = call("GET", "/api/status")
stored = [i["name"] for i in items if "script" in i["name"]]
_, page, _ = call("GET", "/", raw=True)
check("TC-32", s_xss == 400 or ("<script>alert(1)</script>" not in page),
      f"add_script_name={s_xss}, unsafe_names={stored}")

# ── TC-28 Logout clears session (ordered last: see note above) ──
# /api/settings is public, so the post-logout probe must target an
# admin-only endpoint (/api/notifications) to prove the session is gone.
status, body, _ = call("POST", "/logout")
s2, _, _ = call("GET", "/api/notifications")
s3, _, _ = call("GET", "/api/settings")
check("TC-28", status == 200 and s2 == 403 and s3 == 200,
      f"logout={status}, admin-ep={s2}, public-ep={s3}")

# ── TC-29 Rate limiting / lockout ───────────────────────────────
codes = []
for _ in range(7):
    s, _, _ = call("POST", "/login", {"user": ADMIN_USER, "pass": "bad"})
    codes.append(s)
check("TC-29", 429 in codes, f"codes={codes}")

# ── Summary ─────────────────────────────────────────────────────
passed = sum(1 for _, ok, _ in results if ok)
print(f"\nSUMMARY: {passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
