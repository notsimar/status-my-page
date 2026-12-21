"""HTTP error handling for status-my-page.

One place that decides what a failure looks like:

* **API paths** (``/api/...`` and ``/metrics``) always answer with JSON, even
  for errors Flask raises itself (404, 405, 413, 429, ...). Before this, a
  mistyped API path or a wrong method returned Werkzeug's HTML page, which the
  bundled JS could only report as "unexpected token <".
* **Everything else** gets a small styled page instead of the bare Werkzeug
  one, with the status, a plain-language message and the request id.
* **Unexpected exceptions** are logged to ``logs/app.log`` with their traceback
  and the request id, and answered with a generic 500 — the exception text and
  traceback never travel to the client.
* **SQLite contention** is a normal operating condition on a small VPS (the
  healthcheck worker, the notifier and a request can overlap). ``database is
  locked`` becomes ``503`` + ``Retry-After`` instead of a 500.

Every response carries the request id (set by ``logging_setup``), so a user
report of "it said request abc123" maps to one log line and one traceback.
"""
from __future__ import annotations

import logging
import sqlite3

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

_log = logging.getLogger("statuspage.app")

# Path prefixes that belong to machine clients. /metrics is included because
# Prometheus scrapers cannot parse an HTML error page either.
_API_PREFIXES = ("/api/", "/metrics")

_TITLES = {
    400: "Bad request",
    401: "Not authenticated",
    403: "Forbidden",
    404: "Not found",
    405: "Method not allowed",
    409: "Conflict",
    413: "Payload too large",
    415: "Unsupported media type",
    429: "Too many requests",
    500: "Internal server error",
    503: "Temporarily unavailable",
}


def _rid() -> str:
    from statuspage.logging_setup import request_id

    return request_id()


def wants_json() -> bool:
    """True when the caller is an API client rather than a browser."""
    path = request.path or ""
    if path == "/metrics":
        return True
    return path.startswith(_API_PREFIXES)


def _json_error(status: int, message: str, headers: dict | None = None):
    response = jsonify(error=message, status=status, request_id=_rid())
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


def error_response(status: int, message: str, headers: dict | None = None):
    """Render an error in the shape this caller expects."""
    if wants_json():
        return _json_error(status, message, headers)
    body = render_template(
        "error.html",
        status=status,
        title=_TITLES.get(status, "Error"),
        message=message,
        request_id=_rid(),
    )
    return body, status, headers or {}


def _retry_after(exc: HTTPException) -> dict:
    value = exc.get_response().headers.get("Retry-After")
    return {"Retry-After": value} if value else {}


def install_error_handlers(app: Flask) -> None:
    """Register the handlers. Code-specific ones (413, InputRejected) win."""

    @app.errorhandler(HTTPException)
    def _http_exception(exc: HTTPException):
        # Werkzeug's descriptions are plain text and safe to show.
        message = exc.description or exc.name or "request failed"
        return error_response(exc.code or 500, message, _retry_after(exc))

    @app.errorhandler(sqlite3.OperationalError)
    def _db_unavailable(exc: sqlite3.OperationalError):
        # "database is locked" is contention, not corruption: the worker or a
        # second request holds the write lock for a moment. Tell the client to
        # come back rather than reporting a server fault.
        _log.error("DB unavailable on %s %s (rid=%s): %s",
                   request.method, request.path, _rid(), exc, exc_info=exc)
        return error_response(
            503,
            "database is busy — retry in a moment",
            {"Retry-After": "2"},
        )

    @app.errorhandler(sqlite3.DatabaseError)
    def _db_corrupt(exc: sqlite3.DatabaseError):
        _log.error("DB error on %s %s (rid=%s): %s",
                   request.method, request.path, _rid(), exc, exc_info=exc)
        return error_response(500, "the status database could not be read")

    @app.errorhandler(Exception)
    def _unhandled(exc: Exception):
        # Persist the traceback with the request id, then answer generically.
        # The message is deliberately fixed: exception text can carry paths,
        # SQL, hosts or credentials.
        _log.error("UNHANDLED %s %s (rid=%s): %s",
                   request.method, request.path, _rid(),
                   type(exc).__name__, exc_info=exc)
        return error_response(500, "internal server error — quote the request id if you report this")
