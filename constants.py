"""Centralized constants for status-my-page.

All magic numbers, limits, and configuration defaults live here.
"""
from __future__ import annotations

# ── Config backup rotation ──────────────────────────────────────────
NUM_CONFIG_BACKUPS = 5  # How many old versions of config.yaml to keep


# ── Database / History limits ───────────────────────────────────────
MAX_HISTORY_PER_ITEM = 100      # Prune older entries per item to bound table growth
HISTORY_RUNTIME_CAP = 25        # History entries persisted to config.yaml per item (survives restarts)


# ── Authentication / Rate limiting ──────────────────────────────────
MAX_LOGIN_ATTEMPTS = 5          # Failures before IP lockout
LOCKOUT_SECONDS = 30            # How long to block that IP after lockout

MUTATION_MAX = 60               # Max mutations per IP within window
MUTATION_WINDOW = 60            # Mutation rate-limit window (seconds)

MAX_CSRF_FAILURES = 3           # Bad CSRF tokens before session wipe
ADMIN_SESSION_IDLE_TIMEOUT = 300  # 5 min idle before admin session is wiped (sliding: resets on each authenticated request)


# ── Request limits ──────────────────────────────────────────────────
# Hard cap on any request body, enforced by Flask before the view runs.
# Without it Werkzeug buffers an arbitrarily large body into memory, so an
# unauthenticated POST /login with a huge payload is a trivial memory-exhaustion
# DoS. 1 MiB is ~500x the largest legitimate payload (a 2000-char note) and
# still leaves room for verbose healthcheck configs.
MAX_REQUEST_BYTES = 1024 * 1024


# ── Input validation limits ─────────────────────────────────────────
MAX_TEXT_LENGTH = 2000          # Hard cap for free-text fields (notes, etc.)
MAX_NAME_LENGTH = 128           # Service name max length
MAX_USERNAME_LENGTH = 64        # Login username/password per-field max length


# ── Healthcheck defaults ────────────────────────────────────────────
HEALTHCHECK_INTERVAL_DEFAULT = 60    # Seconds between checks
HEALTHCHECK_TIMEOUT_DEFAULT = 10     # Seconds per attempt
HEALTHCHECK_RETRIES_DEFAULT = 2      # Consecutive failures before degraded/red
CURL_MAX_REDIRS = 5                  # Max redirects for curl

# Healthcheck lock stale threshold (seconds)
HEALTHCHECK_LOCK_STALE_SECONDS = 300
HEALTHCHECK_LOCK_REFRESH_SECONDS = 30


# ── Per-check golden-signal metrics ──────────────────────────────────
# One row is written per probe attempt. Retention is per check, not global,
# so one chatty check (short interval) cannot evict every other check's
# samples — same reasoning as MAX_HISTORY_PER_ITEM being per item.
MAX_SAMPLES_PER_CHECK = 1440      # 24h of samples at a 60s interval
# Phase 3 (R1/R2): daily per-service rollups survive sample pruning for a year.
DAILY_ROLLUP_RETENTION_DAYS = 365
UPTIME_HISTORY_DAYS = (30, 90)    # R2 bars/percentages
SPARKLINE_DAYS = 30               # R3 latency trend window
METRICS_WINDOW_DEFAULT_MIN = 60   # default aggregation window for /api/metrics
METRICS_MAX_WINDOW_MIN = 10080    # 7d cap on the requested window (bounds the scan)

# ── Notifications (generic webhook + email relay) ────────────────────
# Unlike Slack (which batches a digest on logout), these are per-event
# alerts for machines and on-call humans: they deliver promptly, so the
# outbox is drained by a background thread rather than at logout.
NOTIFY_MAX_QUEUE = 500            # rows kept in notification_outbox
NOTIFY_MAX_ATTEMPTS = 5           # delivery attempts before the row is dropped
NOTIFY_FLUSH_INTERVAL = 15        # seconds between background drain passes
NOTIFY_HTTP_TIMEOUT = 10          # webhook POST timeout
NOTIFY_SMTP_TIMEOUT = 10          # SMTP connect/read timeout
NOTIFY_MAX_RECIPIENTS = 20
NOTIFY_RETENTION_DAYS = 7         # delivered rows older than this are pruned
NOTIFY_MAX_URL_LEN = 512
NOTIFY_MAX_SUBJECT_LEN = 200


# One-shot healthcheck run bounds (POST /api/healthcheck/run).
# The background worker honors each check's full configured timeout and runs
# concurrently; a one-shot "test now" run must NEVER stall the request, so it
# gets a smaller per-check cap and a hard overall wall-clock budget.
HEALTHCHECK_RUN_HARD_TIMEOUT = 20     # overall budget for a full one-shot run (seconds)
HEALTHCHECK_ONE_SHOT_TIMEOUT_CAP = 15 # max per-check timeout for one-shot (worker ignores this)


# ── Server defaults ─────────────────────────────────────────────────
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8920
DEFAULT_SECRET_KEY_ENV = "STATUS_SECRET_KEY"


# ── Status enum order (for sorting) ─────────────────────────────────
# Red first (worst), then degraded, then green (best)
STATUS_SORT_ORDER = {"red": 0, "degraded": 1, "green": 2}
STATUS_CYCLE = ["green", "degraded", "red"]


# ── Seed items (default services if config empty) ───────────────────
DEFAULT_SEED_ITEMS = [
    "Web Server", "Database", "API Gateway", "CDN", "Auth Service",
    "Payment Processing", "Email Service", "Storage", "Cache Layer",
    "Message Queue", "Search Engine", "ML Pipeline", "Monitoring",
    "Backup System", "DNS",
]


# ── Archive settings ────────────────────────────────────────────────
ARCHIVE_DIR_NAME = "archives"
INSTANCE_DIR_NAME = "instance"
DB_FILENAME = "status.db"
CONFIG_FILENAME = "config.yaml"