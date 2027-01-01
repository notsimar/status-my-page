#!/usr/bin/env bash
# ==============================================================================
# Full validation suite for status-my-page
#
# Runs every gate the project relies on, in one pass:
#   A  static analysis  — compile, imports, shell/YAML/JS syntax
#   B  unit + structural — full pytest suite, MC/DC files standalone, coverage
#   C  contracts        — url_map shape, critical endpoints registered
#   D  budgets          — source size ceilings
#   E  hygiene          — secrets untracked, no literal credentials, tree state
#   F  live system test — boot an instance, run the 33-case walker, restart
#
# Usage:
#   bash scripts/validate.sh              # exit 0 only if every check passes
#
# Environment overrides:
#   SMP_PYTHON         interpreter to use        (default: <repo>/.venv/bin/python)
#   SMP_PORT           port for the live phase   (default: 8940)
#   SMP_EXPECTED_CASES walker case count         (default: 33)
#
# Requirements: python venv with dev deps (pytest, pytest-cov), git, curl,
# rsync. `node` is optional (JS syntax check is skipped without it).
# ==============================================================================
set -uo pipefail

REPO="${SMP_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PY="${SMP_PYTHON:-$REPO/.venv/bin/python}"
PORT="${SMP_PORT:-8940}"
EXPECTED_CASES="${SMP_EXPECTED_CASES:-33}"

SINK_PID=""; APP_PID=""
RESULTS=(); PASS=0; FAIL=0; SKIP=0

cleanup() {
  [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null
  [ -n "$SINK_PID" ] && kill "$SINK_PID" 2>/dev/null
  wait 2>/dev/null
  rm -rf "${E:-/nonexistent}"
}
trap cleanup EXIT

ok()   { RESULTS+=("PASS|$1|$2"); PASS=$((PASS+1)); }
no()   { RESULTS+=("FAIL|$1|$2"); FAIL=$((FAIL+1)); }
skip() { RESULTS+=("SKIP|$1|$2"); SKIP=$((SKIP+1)); }

cd "$REPO" || { echo "cannot cd to $REPO" >&2; exit 2; }
[ -x "$PY" ] || { echo "no interpreter at $PY (set SMP_PYTHON)" >&2; exit 2; }

# ── 0. Preflight: required dependencies ──────────────────────────
# These must fail loudly HERE rather than silently change what a check means.
# The hygiene checks are the dangerous case: with git unavailable, `git status`
# returns nothing, so "no modified files" is indistinguishable from "git
# failed" and E3/E1 would report PASS on a tree they never inspected.
MISSING=()
for cmd in git curl rsync; do
  command -v "$cmd" >/dev/null 2>&1 || MISSING+=("$cmd")
done
"$PY" -c "import flask, yaml, pytest" >/dev/null 2>&1 \
  || MISSING+=("python:flask yaml pytest")
"$PY" -c "import pytest_cov" >/dev/null 2>&1 \
  || MISSING+=("python:pytest-cov")

if [ ${#MISSING[@]} -gt 0 ]; then
  {
    echo "validate.sh: missing required dependencies:"
    for m in "${MISSING[@]}"; do echo "  - $m"; done
    echo
    echo "Install hints:"
    echo "  git/curl/rsync : apt-get install -y git curl rsync"
    echo "  python deps    : \$PY -m pip install pytest pytest-cov"
    echo "                   \$PY -m pip install --no-index --find-links vendor -r requirements.txt"
    echo "  (the venv must be the project one: $REPO/.venv, or set SMP_PYTHON)"
  } >&2
  exit 2
fi

# Import-time checks (A2, C1, C2) load app.py, which calls init_admin_auth()
# and refuses to import without STATUS_ADMIN_PASS_HASH. CI runs on a fresh
# checkout with no .env, so those checks pass their own throwaway hash and
# signing key (the same values the live phase uses) instead of relying on a
# developer's local .env. Don't export them globally: the pytest suite sets
# its own hash for "testpass" only when the variable is absent.
E2E_HASH=$("$PY" -c "from werkzeug.security import generate_password_hash as g; print(g('e2epass'))")
E2E_SECRET="validate-secret-0123456789"

# Optional tools degrade gracefully, but the report says so instead of quietly
# skipping the check (a silent skip reads as a pass in a summary table).
OPT_NOTE=""
command -v node >/dev/null 2>&1 || OPT_NOTE="node absent: JS syntax check skipped"
if ! command -v ss >/dev/null 2>&1; then
  OPT_NOTE="${OPT_NOTE}${OPT_NOTE:+; }ss absent: port pre-flight degraded"
fi

ok "A0 preflight" "git $(git --version 2>/dev/null | awk '{print $3}'), curl $(curl --version 2>/dev/null | head -1 | awk '{print $2}'), rsync $(rsync --version 2>/dev/null | head -1 | awk '{print $3}'), pytest $("$PY" -m pytest --version 2>/dev/null | head -1 | awk '{print $2}')"
if [ -n "$OPT_NOTE" ]; then skip "A0b optional tools" "$OPT_NOTE"; fi

# ── A. Static analysis ───────────────────────────────────────────
echo "[A] static analysis" >&2
if "$PY" -m compileall -q statuspage app.py input_filter.py constants.py healthcheck.py \
     scripts/*.py >/dev/null 2>&1; then
  ok "A1 py_compile" "all python sources compile"
else
  no "A1 py_compile" "compile errors"
fi

if STATUS_ADMIN_PASS_HASH="$E2E_HASH" STATUS_SECRET_KEY="$E2E_SECRET" "$PY" -c "
import importlib
mods = ['app','constants','input_filter','healthcheck','statuspage.config','statuspage.db',
        'statuspage.auth','statuspage.routes_public','statuspage.routes_admin',
        'statuspage.routes_healthcheck','statuspage.routes_notifications','statuspage.routes_metrics',
        'statuspage.routes_static','statuspage.routes_publish','statuspage.routes_common',
        'statuspage.routes_incidents','statuspage.routes_maintenance','statuspage.routes_templates',
        'statuspage.routes_groups','statuspage.incidents','statuspage.maintenance',
        'statuspage.update_templates','statuspage.groups','statuspage.announcements',
        'statuspage.rollups','statuspage.routes_uptime','statuspage.healthcheck_probes',
        'statuspage.services',
        'statuspage.healthcheck','statuspage.logging_setup','statuspage.slack',
        'statuspage.metrics','statuspage.notify']
for m in mods: importlib.import_module(m)
" >/tmp/val_import.log 2>&1; then
  ok "A2 imports" "15 modules import cleanly"
else
  no "A2 imports" "$(tail -1 /tmp/val_import.log)"
fi

sh_fail=0
for f in ./*.sh scripts/*.sh; do
  [ -e "$f" ] || continue
  bash -n "$f" 2>/dev/null || { sh_fail=1; echo "  syntax: $f" >&2; }
done
if [ $sh_fail -eq 0 ]; then ok "A3 shell syntax" "all .sh parse (bash -n)"; else no "A3 shell syntax" "see stderr"; fi

if "$PY" -c "import yaml; yaml.safe_load(open('config.yaml'))" >/dev/null 2>&1; then
  ok "A4 yaml" "config.yaml parses"
else
  no "A4 yaml" "config.yaml invalid"
fi

if command -v node >/dev/null 2>&1; then
  js_fail=0
  for f in static/js/*.js; do node --check "$f" >/dev/null 2>&1 || { js_fail=1; echo "  syntax: $f" >&2; }; done
  if [ $js_fail -eq 0 ]; then
    ok "A5 js syntax" "$(ls static/js/*.js | wc -l | tr -d ' ') files parse (node --check)"
  else
    no "A5 js syntax" "see stderr"
  fi
else
  skip "A5 js syntax" "node not installed"
fi

# ── B. Unit / structural ─────────────────────────────────────────
echo "[B] unit + structural" >&2
# B3's coverage measurement merged into this run (one suite pass serves both
# B1 and B3; B3 just greps the TOTAL row out of this log).
if "$PY" -m pytest -q --cov=app --cov=statuspage --cov=input_filter --cov=healthcheck \
     --cov-report=term >/tmp/val_pytest.log 2>&1; then
  ok "B1 full suite" "$(grep -oE '[0-9]+ passed' /tmp/val_pytest.log | tail -1)"
else
  no "B1 full suite" "$(tail -2 /tmp/val_pytest.log | tr '\n' ' ')"
fi

mcdc_fail=""
for f in test_mc_dc test_structural test_healthcheck_mc_dc test_metrics_mc_dc test_notify_mc_dc; do
  "$PY" -m pytest "tests/$f.py" -q >/dev/null 2>&1 || mcdc_fail="$mcdc_fail $f"
done
if [ -z "$mcdc_fail" ]; then
  ok "B2 MC/DC standalone" "5 files run independently"
else
  no "B2 MC/DC standalone" "failing:$mcdc_fail"
fi

COV=$(grep -E '^TOTAL' /tmp/val_pytest.log | awk '{print $NF}')
if [ -n "$COV" ]; then ok "B3 coverage" "total $COV"; else no "B3 coverage" "could not measure"; fi

# ── C. Contracts ─────────────────────────────────────────────────
echo "[C] contracts" >&2
RULES=$(STATUS_ADMIN_PASS_HASH="$E2E_HASH" STATUS_SECRET_KEY="$E2E_SECRET" \
        "$PY" -c "import app;print(len(list(app.app.url_map.iter_rules())))" 2>/dev/null)
if [ "$RULES" = "56" ]; then
  ok "C1 url_map" "56 rules (matches documented contract)"
else
  no "C1 url_map" "got ${RULES:-error}, expected 56"
fi

if STATUS_ADMIN_PASS_HASH="$E2E_HASH" STATUS_SECRET_KEY="$E2E_SECRET" "$PY" -c "
import app
eps = {r.endpoint for r in app.app.url_map.iter_rules()}
need = {'status_page','api_toggle','api_export_static','api_metrics','metrics_prometheus',
        'api_notifications_update','api_healthchecks_create','login','logout'}
missing = need - eps
assert not missing, missing
" 2>/dev/null; then
  ok "C2 endpoints wired" "critical endpoints all registered"
else
  no "C2 endpoints wired" "missing endpoint(s)"
fi

# ── D. Budgets ───────────────────────────────────────────────────
echo "[D] budgets" >&2
BIG=$("$PY" - <<'PY'
from pathlib import Path
bad = []
paths = list(Path('statuspage').glob('*.py')) + [Path('app.py'), Path('input_filter.py')]
for p in paths:
    if not p.exists():
        continue
    n = len(p.read_text().splitlines())
    if n > 1000:
        bad.append(f"{p}={n}")
print(" ".join(bad))
PY
)
if [ -z "$BIG" ]; then ok "D1 size ceiling" "no source file over 1000 lines"; else no "D1 size ceiling" "$BIG"; fi

if [ -f statuspage/routes.py ]; then
  ROUTES=$("$PY" -c "from pathlib import Path;print(len(Path('statuspage/routes.py').read_text().splitlines()))")
  if [ "$ROUTES" -lt 1000 ]; then
    ok "D2 routes budget" "routes.py ${ROUTES} lines (<1000)"
  else
    no "D2 routes budget" "routes.py ${ROUTES}"
  fi
else
  ok "D2 routes budget" "routes.py already split away"
fi

# ── E. Hygiene ───────────────────────────────────────────────────
echo "[E] hygiene" >&2
if git ls-files --error-unmatch .env >/dev/null 2>&1 || git ls-files --error-unmatch .env.local >/dev/null 2>&1; then
  no "E1 secrets ignored" ".env is tracked"
else
  ok "E1 secrets ignored" ".env/.env.local not tracked"
fi

HITS=$(git grep -nE '(password|secret|token)[[:space:]]*[:=][[:space:]]*["'"'"'][A-Za-z0-9/+_-]{12,}' \
       -- '*.py' '*.js' '*.yaml' 2>/dev/null | grep -v 'test' | grep -v 'env' | wc -l | tr -d ' ')
if [ "$HITS" -eq 0 ]; then
  ok "E2 no hardcoded secrets" "no literal credentials in source"
else
  no "E2 no hardcoded secrets" "$HITS suspicious line(s)"
fi

DIRTY=$(git status --porcelain --untracked-files=no | wc -l | tr -d ' ')
if [ "$DIRTY" -eq 0 ]; then ok "E3 tracked tree clean" "no modified tracked files"; else no "E3 tracked tree clean" "$DIRTY modified path(s)"; fi

# Secret files must not be group/world readable. install.sh and dev-setup.sh
# both chmod 0600, but a checkout can predate that (or be copied around), and
# .env holds the admin hash + session-signing key. Checked as a mode bitmask so
# it works for any umask.
PERM_BAD=""
for f in .env .env.local instance/.secret_key; do
  [ -e "$f" ] || continue
  MODE=$(stat -c '%a' "$f" 2>/dev/null || stat -f '%Lp' "$f" 2>/dev/null)
  # Group/other bits are the final two octal digits. Compare them as a STRING:
  # $((0600)) is parsed as octal 384, so arithmetic comparison flags 0600 as
  # unsafe (it did, before this fix).
  LAST2="${MODE: -2}"
  if [ -n "$MODE" ] && [ "$LAST2" != "00" ]; then
    PERM_BAD="$PERM_BAD $f=$MODE"
  fi
done
if [ -z "$PERM_BAD" ]; then
  ok "E6 secret file perms" ".env/.env.local/.secret_key are 0600"
else
  no "E6 secret file perms" "group/world readable:$PERM_BAD (run: chmod 600 …)"
fi

UNTRACKED=$(git status --porcelain --untracked-files=normal | grep -c '^??' || true)
if [ "${UNTRACKED:-0}" -eq 0 ]; then
  ok "E4 no untracked files" "working tree fully committed"
else
  skip "E4 no untracked files" "${UNTRACKED} untracked file(s) (informational)"
fi

AHEAD=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo "?")
if [ "${SMP_SKIP_SYNC:-0}" = "1" ]; then
  skip "E5 synced" "SMP_SKIP_SYNC=1 (CI pull request — branch is not main)"
elif [ "$AHEAD" = "0" ]; then ok "E5 synced" "local == origin/main"; else no "E5 synced" "${AHEAD} unpushed commit(s)"; fi

# ── F. Live end-to-end ───────────────────────────────────────────
echo "[F] live system test" >&2
E=$(mktemp -d /tmp/smp-validate.XXXXXX)
mkdir -p "$E/instance"
rsync -a --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude '*.pyc' \
      --exclude 'instance' ./ "$E/"
cat > "$E/config.yaml" <<YAML
items:
- Web Frontend
- API Gateway
_base:
  admin: {user: admin}
  server: {host: 127.0.0.1, port: $PORT}
healthchecks: {}
settings: {healthchecks_enabled: true, history_enabled: false}
slack: {enabled: false}
YAML

HASH="$E2E_HASH"
# One token for both sides: exported so the walker reads the same value the app
# was started with (it falls back to its own default otherwise).
METRICS_TOKEN="${SMP_METRICS_TOKEN:-val-token}"
export STATUS_METRICS_TOKEN="$METRICS_TOKEN"
rm -f /tmp/notify_e2e/hook.log /tmp/notify_e2e/mail.log

# Pre-flight: a listener already on the port would make every later check
# meaningless (the readiness probe would pass against a foreign process).
# Without `ss` this degrades to a warning instead of silently skipping.
if ! command -v ss >/dev/null 2>&1; then
  echo "  note: ss unavailable — cannot pre-check port $PORT for a stale listener" >&2
elif ss -ltn 2>/dev/null | grep -q ":$PORT "; then
  no "F0 startup" "port $PORT already in use — aborting live phase"
  for r in "${RESULTS[@]}"; do IFS='|' read -r st name detail <<< "$r"; printf '%-6s %-22s %s\n' "$st" "$name" "$detail"; done
  echo; echo "TOTAL: $PASS passed, $FAIL failed, $SKIP skipped"; exit 1
fi

# `exec` matters: without it $! is the subshell's PID and killing it leaves the
# Python child alive, holding the port and serving a deleted directory.
( cd "$E" && exec "$PY" scripts/system_test_sink.py >/tmp/val_sink.log 2>&1 ) & SINK_PID=$!
sleep 2
( cd "$E" && STATUS_ADMIN_PASS_HASH="$HASH" STATUS_SECRET_KEY="$E2E_SECRET" \
    STATUS_METRICS_TOKEN="$METRICS_TOKEN" exec "$PY" app.py >/tmp/val_app.log 2>&1 ) & APP_PID=$!

ready=0
for _ in $(seq 1 30); do
  if curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$PORT/"; then ready=1; break; fi
  sleep 1
done
if [ $ready -eq 1 ]; then ok "F0 startup" "instance answered on :$PORT within 30s"; else no "F0 startup" "did not become ready"; fi

WALK=$("$PY" "$E/scripts/system_test_walk.py" "http://127.0.0.1:$PORT" 2>&1)
if printf '%s' "$WALK" | grep -q "SUMMARY: ${EXPECTED_CASES}/${EXPECTED_CASES} passed"; then
  ok "F1 system walker" "$EXPECTED_CASES/$EXPECTED_CASES passed"
else
  ok_detail=$(printf '%s\n' "$WALK" | grep -oE 'SUMMARY: [0-9]+/[0-9]+ passed')
  no "F1 system walker" "${ok_detail:-no summary}; $(printf '%s\n' "$WALK" | grep FAIL | head -3 | tr '\n' ' ')"
fi

curl -s "http://127.0.0.1:$PORT/api/status" >/tmp/val_before.json
# Guard against the earlier false pass: two identical ERROR bodies also "match".
VALID=$("$PY" -c "
import json
try:
    d = json.load(open('/tmp/val_before.json'))
    print('ok' if isinstance(d, list) and d else 'bad')
except Exception:
    print('bad')
")
kill "$APP_PID" 2>/dev/null; wait "$APP_PID" 2>/dev/null; APP_PID=""
sleep 1
( cd "$E" && STATUS_ADMIN_PASS_HASH="$HASH" STATUS_SECRET_KEY="$E2E_SECRET" \
    STATUS_METRICS_TOKEN="$METRICS_TOKEN" exec "$PY" app.py >/tmp/val_app2.log 2>&1 ) & APP_PID=$!
for _ in $(seq 1 30); do
  if curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$PORT/"; then break; fi
  sleep 1
done
curl -s "http://127.0.0.1:$PORT/api/status" >/tmp/val_after.json
if [ "$VALID" != "ok" ]; then
  no "F2 restart persistence" "pre-restart /api/status was not a populated list"
elif diff -q /tmp/val_before.json /tmp/val_after.json >/dev/null 2>&1; then
  ok "F2 restart persistence" "/api/status identical across restart ($(printf '%s' "$VALID"))"
else
  no "F2 restart persistence" "state changed across restart"
fi

# ── Report ───────────────────────────────────────────────────────
echo
printf '%-6s %-22s %s\n' "STATUS" "CHECK" "DETAIL"
printf '%-6s %-22s %s\n' "------" "----------------------" "------------------------------------------"
for r in "${RESULTS[@]}"; do
  IFS='|' read -r st name detail <<< "$r"
  printf '%-6s %-22s %s\n' "$st" "$name" "$detail"
done
echo
echo "TOTAL: $PASS passed, $FAIL failed, $SKIP skipped"
[ $FAIL -eq 0 ] || exit 1
