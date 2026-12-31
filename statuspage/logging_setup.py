"""Request + application logging for status-my-page.

Three files under ``logs/`` (all rotated, all plain text so ``tail``/``grep``/
``awk`` keep working on an installed box):

  access.log  one line per request — client IP, browser summary, method, path,
              status, duration, size, user agent, request id
  app.log     application and security events (logins, lockouts, config
              mistakes) plus every unhandled exception with its traceback

Persistence rules:

* **Rotation is safe with several gunicorn workers.** Each worker opens its own
  handler on the same path; the stdlib rollover is not safe against that (both
  workers see the limit, both rename, and the loser either raises
  FileNotFoundError or keeps appending to a file that has been renamed away).
  :class:`SafeRotatingFileHandler` serialises the rollover through a ``.lock``
  sidecar and reopens when a sibling rotated the file underneath it.
* **Tracebacks land in app.log, not just gunicorn's stderr.** Flask logs
  unhandled exceptions through the ``app`` logger, which had no file handler
  configured; it is attached here alongside ``__main__`` (``python app.py``).
* **Every request carries an id.** A caller-supplied ``X-Request-ID`` is
  honoured when it looks sane, otherwise one is generated. It is echoed in the
  response header, in the access line, and in error payloads, so a user can
  quote one string and an operator can grep for it.

Tuning (environment, all optional):
  STATUS_LOG_LEVEL       DEBUG/INFO/WARNING/ERROR  (default INFO)
  STATUS_LOG_MAX_BYTES   size before rotation      (default 5 MiB)
  STATUS_LOG_BACKUPS     rotated files kept        (default 3)
"""
from __future__ import annotations

import contextlib
import ipaddress
import logging
import logging.handlers
import os
import re
import time
import uuid
from pathlib import Path

from flask import g, has_app_context, request

from statuspage.config import get_base_dir

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX: rotation is best-effort
    fcntl = None

_LOG_DIR: Path | None = None

# ── Tunables ────────────────────────────────────────────────────────

DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUPS = 3

_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def log_level() -> int:
    """Numeric level from STATUS_LOG_LEVEL; INFO on an unrecognised value."""
    raw = os.environ.get("STATUS_LOG_LEVEL", "").strip().upper()
    level = getattr(logging, raw, None) if raw else None
    return level if isinstance(level, int) else logging.INFO


def log_max_bytes() -> int:
    return _env_int("STATUS_LOG_MAX_BYTES", DEFAULT_MAX_BYTES, minimum=1024)


def log_backups() -> int:
    return _env_int("STATUS_LOG_BACKUPS", DEFAULT_BACKUPS, minimum=0)


# ── Multi-process safe rotating handler ─────────────────────────────

class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates several processes on one file.

    Gunicorn's workers each open the same path. The stdlib implementation would
    race: two workers roll at once, one rename fails with FileNotFoundError, and
    the survivor's sibling keeps writing to a file that has been renamed. Three
    guards fix that:

    * writers take a **shared** flock around (reopen-if-rotated + write), and the
      rollover takes it **exclusive**, so a rename can never land between a
      writer's inode check and its write — that window is exactly where records
      used to disappear;
    * every write re-checks the file's inode and reopens when a sibling rolled
      it, so output continues in the new file instead of the harvested one;
    * the rollover decision and the rename happen under the exclusive lock, so
      only one process rotates at a time and the loser does not raise.
    """

    def __init__(self, filename, maxBytes=0, backupCount=0, encoding=None,
                 delay=False):
        self._lock_path = f"{filename}.lock"
        self._ino: int | None = None
        super().__init__(filename, maxBytes=maxBytes, backupCount=backupCount,
                         encoding=encoding, delay=delay)

    # -- locking ----------------------------------------------------
    @contextlib.contextmanager
    def _locked(self, exclusive: bool = True):
        """flock the sidecar. Shared for writes, exclusive for rollover.

        Never nest this: ``emit`` takes the shared lock, and if a rollover is
        due it releases first and re-takes it exclusively (calling the stdlib
        ``doRollover`` directly). Two descriptors in one process conflict, so
        nesting would deadlock rather than upgrade.
        """
        fd = None
        if fcntl is not None:
            try:
                fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                fd = None
        try:
            yield
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    # -- inode tracking ---------------------------------------------
    def _open(self):
        stream = super()._open()
        try:
            self._ino = os.stat(self.baseFilename).st_ino
        except OSError:
            self._ino = None
        return stream

    def _reopen_if_rotated(self) -> None:
        if self.stream is None:
            self.stream = self._open()
            return
        try:
            ino = os.stat(self.baseFilename).st_ino
        except OSError:
            return
        if ino != self._ino:
            self.close()
            self.stream = self._open()

    def _size(self) -> int:
        try:
            return os.path.getsize(self.baseFilename)
        except OSError:
            return 0

    def emit(self, record):
        try:
            message = self.format(record)
            with self._locked(exclusive=False):
                self._reopen_if_rotated()
                self.stream.write(message + self.terminator)
                self.flush()
            if self.maxBytes > 0 and self._size() >= self.maxBytes:
                with self._locked():
                    if self._size() >= self.maxBytes:
                        super().doRollover()  # stdlib: no nested lock
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)

    def close(self):
        self._ino = None
        super().close()

    # -- rotation ---------------------------------------------------
    def shouldRollover(self, record):
        # Deliberately size-based: the inherited check uses this process's own
        # stream offset, which says nothing about what the other worker wrote.
        return self.maxBytes > 0 and self._size() >= self.maxBytes

    def doRollover(self):
        with self._locked():
            super().doRollover()


# ── Logger wiring ───────────────────────────────────────────────────

_ACCESS = ("statuspage.access", "access.log")
_APP_TARGETS = (
    ("statuspage.app", "app.log"),   # auth/security + error handler records
    ("app", "app.log"),              # Flask's own logger: "Exception on /path"
    ("__main__", "app.log"),         # `python app.py`
)


def _setup_logger(name: str, filename: str) -> logging.Logger:
    """Attach one managed rotating handler, replacing a stale one.

    "Managed" handlers are ours: tagging them lets a re-init (gunicorn worker
    fork, or a test pointing _LOG_DIR somewhere else) move the logger to the
    new directory instead of silently keeping the old file open.
    """
    logger = logging.getLogger(name)
    logger.setLevel(log_level())
    for handler in list(logger.handlers):
        if getattr(handler, "_smp_managed", False):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    if not any(getattr(h, "_smp_managed", False) for h in logger.handlers):
        handler = SafeRotatingFileHandler(
            _LOG_DIR / filename,
            maxBytes=log_max_bytes(),
            backupCount=log_backups(),
        )
        handler._smp_managed = True
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
        logger.addHandler(handler)
        logger.propagate = False  # never double-write via the root logger
    return logger


access_logger: logging.Logger | None = None
app_logger: logging.Logger | None = None


def init_logging() -> None:
    """Create the log directory and loggers. Called once from app.py."""
    global access_logger, app_logger, _LOG_DIR
    _LOG_DIR = get_base_dir() / "logs"
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    access_logger = _setup_logger(*_ACCESS)
    app_logger = _setup_logger(*_APP_TARGETS[0])
    for name, filename in _APP_TARGETS[1:]:
        _setup_logger(name, filename)


# ── Request id ──────────────────────────────────────────────────────

def _new_request_id() -> str:
    return uuid.uuid4().hex


def resolve_request_id() -> str:
    """Honour a caller's X-Request-ID when it is safe, else mint one.

    The header ends up in a log line, so it is restricted to a conservative
    charset (no quotes, brackets or control characters that could forge a log
    entry). Anything else is replaced rather than logged.
    """
    supplied = (request.headers.get("X-Request-ID") or "").strip()
    return supplied if _REQUEST_ID_RE.match(supplied) else _new_request_id()


def request_id() -> str:
    """Current request's id, or "-" outside a request (worker threads, CLI)."""
    if not has_app_context():
        return "-"
    return getattr(g, "request_id", None) or "-"


# ── Request info extraction ─────────────────────────────────────────

def _trusted_proxy_config() -> tuple[str, list]:
    """Parse ``STATUS_TRUST_PROXY`` into (mode, networks).

    Modes: ``off`` (unset — trust nobody), ``any`` (1/true/yes — trust any
    peer, legacy), ``list`` (comma-separated IPs/CIDRs of trusted proxies).
    Invalid list entries are ignored; a list with no valid entry trusts nobody.
    """
    raw = os.environ.get("STATUS_TRUST_PROXY", "").strip()
    if not raw:
        return "off", []
    if raw.lower() in ("1", "true", "yes"):
        return "any", []
    nets = []
    for entry in raw.replace(";", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return "list", nets


def client_ip() -> str:
    """Single client-IP resolver for logs and auth rate limits (D4).

    ``STATUS_TRUST_PROXY``:
      unset / 0             — XFF ignored, remote_addr wins (default)
      1 / true / yes        — trust any peer; leftmost XFF entry (legacy; only
                              safe when the proxy overwrites the header)
      10.0.0.5,10.0.0.0/24  — trust only those direct-peer addresses; walk XFF
                              right-to-left, skipping trusted proxy hops, and
                              return the first untrusted IP. This stays correct
                              with an appending proxy (nginx
                              ``$proxy_add_x_forwarded_for``) because a
                              client-supplied leftmost entry is not believed.

    The same resolver feeds access logs AND auth rate-limit keying, so behind
    a reverse proxy one person's bad logins lock out only that person, and a
    directly exposed app cannot be spoofed into dodging a lockout.
    """
    remote = request.remote_addr or "-"
    mode, nets = _trusted_proxy_config()
    if mode == "off":
        return remote
    try:
        remote_addr = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if mode == "list" and not any(remote_addr in n for n in nets):
        return remote

    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [h.strip() for h in forwarded.split(",") if h.strip()]
    if mode == "any":
        candidate = hops[0] if hops else ""
        try:
            ipaddress.ip_address(candidate)
            return candidate
        except ValueError:
            return remote

    # mode == "list": right-to-left, skipping hops that are trusted proxies.
    fallback = remote
    for hop in reversed(hops):
        try:
            addr = ipaddress.ip_address(hop)
        except ValueError:
            continue
        if any(addr in n for n in nets):
            fallback = hop  # a trusted hop: only used if nothing untrusted
            continue
        return hop
    return fallback


def browser_summary() -> str:
    """Compact browser/platform summary parsed from the User-Agent."""
    ua = request.headers.get("User-Agent", "")
    if not ua:
        return "-"

    browser = "Other"
    for name, markers in (
        ("Firefox", ("Firefox/",)),
        ("Edge", ("Edg/", "Edge/")),
        ("Safari", ("Safari/",)),
        ("Chrome", ("Chrome/", "Chromium")),
        ("curl", ("curl/",)),
    ):
        if any(m in ua for m in markers):
            browser = name
            break

    os_name = "Unknown-OS"
    for name, marker in (
        ("Windows", "Windows"),
        ("Android", "Android"),
        ("iOS", "iPhone"),
        ("macOS", "Macintosh"),
        ("Linux", "Linux"),
    ):
        if marker in ua:
            os_name = name
            break

    return f"{browser}/{os_name}"


# ── Flask hooks ─────────────────────────────────────────────────────

def register_request_logging(app) -> None:
    """Attach request-id assignment and the access-log hooks to the app."""

    @app.before_request
    def _log_start_timer():
        request._sp_start_time = time.perf_counter()
        g.request_id = resolve_request_id()

    @app.after_request
    def _log_request(response):
        rid = request_id()
        # Echoed even when logging is not initialised: an operator can still
        # correlate a browser report with gunicorn's own error log.
        response.headers.setdefault("X-Request-ID", rid)

        if access_logger is None:
            return response  # logging not initialized (e.g. bare test client)

        duration_ms = 0.0
        start = getattr(request, "_sp_start_time", None)
        if start is not None:
            duration_ms = (time.perf_counter() - start) * 1000

        ua = request.headers.get("User-Agent", "-")[:200]
        # Log-forgery guard: strip control chars so a crafted UA cannot
        # inject fake log lines into access.log.
        ua = ua.replace("\n", "\\n").replace("\r", "\\r").replace("\t", " ")
        access_logger.log(
            logging.ERROR if response.status_code >= 500 else logging.INFO,
            '%s %s "%s %s" %d %.1fms %db ua="%s" rid=%s [%s]',
            client_ip(),
            browser_summary(),
            request.method,
            request.path,
            response.status_code,
            duration_ms,
            response.calculate_content_length() or 0,
            ua,
            rid,
            client_ip(),  # repeated at end for easy awk '{print $NF}' extraction
        )
        return response
