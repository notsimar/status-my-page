"""Observability: request ids, persisted logs, safe rotation, error envelopes.

Covers the polish pass that made failures diagnosable:

  O1  every response carries X-Request-ID (supplied ids honoured, hostile ones
      replaced) and the access line repeats it
  O2  5xx access lines are logged at ERROR so `grep ERROR logs/access.log`
      finds them without reading every line
  O3  unhandled exceptions are persisted to app.log with traceback + request id
      and never leak their text to the client
  O4  API paths answer JSON for 404/405/500/503, browsers get the error page
  O5  sqlite contention is 503 + Retry-After, not a 500
  O6  rotation survives several processes on one file (the gunicorn shape) and
      a worker reopens a file rotated by a sibling
  O7  log level / size / backup count are configurable from the environment
"""

import logging
import multiprocessing
import os
import re
import sqlite3
import sys
from pathlib import Path

import flask
import pytest

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import statuspage.logging_setup as ls  # noqa: E402
from statuspage.errors import install_error_handlers  # noqa: E402

HEX_ID = re.compile(r"^[0-9a-f]{32}$")


# ── Fixtures ───────────────────────────────────────────────────────

@pytest.fixture()
def logs(A):
    """Loggers pointed at the conftest temp base dir; yields that logs/ path."""
    ls.init_logging()
    yield ls._LOG_DIR


@pytest.fixture()
def api_client(logs):
    """Bare Flask app carrying only the request-id hooks and error handlers.

    Kept separate from the product app so the fault routes used here cannot
    leak into the shared url_map (or into the contract check that counts it).
    """
    bare = flask.Flask("obs-bare", template_folder=str(BASE / "templates"))
    bare.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
    ls.register_request_logging(bare)
    install_error_handlers(bare)

    @bare.route("/api/boom")
    def _boom():
        raise RuntimeError("kaboom-secret-detail")

    @bare.route("/api/busy")
    def _busy():
        raise sqlite3.OperationalError("database is locked")

    @bare.route("/page/boom")
    def _page_boom():
        raise RuntimeError("kaboom-secret-detail")

    @bare.route("/api/ok")
    def _ok():
        return {"ok": True}

    return bare.test_client()


def _access(logs: Path) -> str:
    return (logs / "access.log").read_text()


def _app_log(logs: Path) -> str:
    return (logs / "app.log").read_text()


# ── O1: request ids ────────────────────────────────────────────────

class TestRequestId:
    def test_generated_when_absent(self, client, logs):
        r = client.get("/")
        rid = r.headers.get("X-Request-ID")
        assert rid and HEX_ID.match(rid), rid

    def test_supplied_id_is_echoed_and_logged(self, client, logs):
        r = client.get("/", headers={"X-Request-ID": "trace-abc_123.4"})
        assert r.headers["X-Request-ID"] == "trace-abc_123.4"
        assert "rid=trace-abc_123.4" in _access(logs)

    def test_hostile_id_is_replaced_not_logged(self, client, logs):
        evil = '"><script>alert(1)</script>'
        r = client.get("/", headers={"X-Request-ID": evil})
        rid = r.headers["X-Request-ID"]
        assert rid != evil
        assert HEX_ID.match(rid)
        assert "script" not in _access(logs)

    def test_id_matches_access_line_status(self, client, logs):
        r = client.get("/api/status")
        rid = r.headers["X-Request-ID"]
        line = [ln for ln in _access(logs).splitlines() if rid in ln][-1]
        assert '"GET /api/status" 200' in line

    def test_5xx_access_line_is_error_level(self, api_client, logs):
        r = api_client.get("/api/boom")
        assert r.status_code == 500
        rid = r.headers["X-Request-ID"]
        line = [ln for ln in _access(logs).splitlines() if rid in ln][-1]
        assert "ERROR" in line and " 500 " in line


# ── O3: exceptions persisted, not leaked ───────────────────────────

class TestUnhandledException:
    def test_api_500_is_json_with_request_id(self, api_client):
        r = api_client.get("/api/boom")
        assert r.status_code == 500
        assert r.is_json
        body = r.get_json()
        assert body["status"] == 500
        assert body["request_id"] == r.headers["X-Request-ID"]
        assert "internal server error" in body["error"]

    def test_api_500_does_not_leak_details(self, api_client):
        body = api_client.get("/api/boom").get_data(as_text=True)
        for leak in ("kaboom-secret-detail", "Traceback", "RuntimeError",
                     str(BASE)):
            assert leak not in body

    def test_traceback_persisted_with_request_id(self, api_client, logs):
        rid = api_client.get("/api/boom").headers["X-Request-ID"]
        content = _app_log(logs)
        assert "UNHANDLED GET /api/boom" in content
        assert f"rid={rid}" in content
        assert "RuntimeError: kaboom-secret-detail" in content
        assert "Traceback (most recent call last)" in content

    def test_browser_500_renders_page_without_details(self, api_client):
        r = api_client.get("/page/boom")
        assert r.status_code == 500
        assert r.content_type.startswith("text/html")
        body = r.get_data(as_text=True)
        assert ">500<" in body
        assert "Internal server error" in body
        assert r.headers["X-Request-ID"] in body
        assert "kaboom-secret-detail" not in body
        assert "Traceback" not in body


# ── O4/O5: error envelopes ─────────────────────────────────────────

class TestErrorEnvelopes:
    def test_api_unknown_path_is_json_404(self, client, logs):
        r = client.get("/api/definitely-not-a-route")
        assert r.status_code == 404
        assert r.is_json
        assert r.get_json()["status"] == 404

    def test_api_wrong_method_is_json_405(self, client, logs):
        r = client.get("/api/add")  # POST-only
        assert r.status_code == 405
        assert r.is_json
        assert r.get_json()["status"] == 405

    def test_metrics_endpoint_errors_as_json(self, client, logs, monkeypatch):
        monkeypatch.delenv("STATUS_METRICS_TOKEN", raising=False)
        r = client.get("/metrics")
        assert r.status_code == 404
        assert r.is_json, "a Prometheus scraper cannot parse an HTML error page"

    def test_browser_404_is_a_styled_page(self, client, logs):
        r = client.get("/definitely-not-a-route")
        assert r.status_code == 404
        assert r.content_type.startswith("text/html")
        body = r.get_data(as_text=True)
        assert "Not found" in body
        assert "request id:" in body
        assert r.headers["X-Request-ID"] in body

    def test_database_busy_is_503_with_retry_after(self, api_client, logs):
        r = api_client.get("/api/busy")
        assert r.status_code == 503
        assert r.headers.get("Retry-After") == "2"
        assert r.is_json
        assert r.get_json()["status"] == 503
        assert "DB unavailable" in _app_log(logs)

    def test_success_is_untouched(self, api_client):
        r = api_client.get("/api/ok")
        assert r.status_code == 200
        assert r.get_json() == {"ok": True}

    def test_contract_url_map_unchanged(self, A):
        assert len(list(A.app.url_map.iter_rules())) == 30


# ── O6: rotation ───────────────────────────────────────────────────

def _handler(tmp_path, max_bytes=2048, backups=2):
    return ls.SafeRotatingFileHandler(
        str(tmp_path / "rot.log"), maxBytes=max_bytes, backupCount=backups
    )


def _rotation_writer(path: str, tag: str) -> None:
    """Child process: hammer one shared log file so rotations overlap.

    8 KiB × 10 backups comfortably retains both writers' 300 lines, so the
    assertions can require every record — with a smaller budget the older
    writer's lines would age out legitimately and prove nothing.
    """
    handler = ls.SafeRotatingFileHandler(path, maxBytes=8192, backupCount=10)
    handler.setFormatter(logging.Formatter(ls._LOG_FORMAT, ls._DATE_FORMAT))
    log = logging.getLogger(f"mp-{tag}-{os.getpid()}")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    log.propagate = False
    for i in range(300):
        log.info("%s %04d %s", tag, i, "z" * 30)
    handler.close()


class TestSafeRotation:
    def test_rolls_over_and_keeps_backups(self, tmp_path):
        handler = _handler(tmp_path)
        logger = logging.getLogger(f"rot-test-{id(handler)}")
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        logger.propagate = False
        try:
            for i in range(400):
                logger.info("line %03d %s", i, "x" * 40)
        finally:
            logger.removeHandler(handler)
            handler.close()
        assert (tmp_path / "rot.log").exists()
        assert (tmp_path / "rot.log.1").exists()
        assert not (tmp_path / "rot.log.3").exists(), "backupCount not honoured"
        assert "line 399" in (tmp_path / "rot.log").read_text()

    def test_reopens_after_sibling_rotates(self, tmp_path):
        handler = _handler(tmp_path, max_bytes=10 * 1024 * 1024)
        record = logging.LogRecord("t", logging.INFO, __file__, 0, "first", None, None)
        handler.emit(record)
        handler.close()  # release the descriptor, keep the handler configured
        os.rename(tmp_path / "rot.log", tmp_path / "rot.log.1")

        handler.stream = handler._open()  # a live handler would already hold one
        handler.emit(logging.LogRecord("t", logging.INFO, __file__, 0, "second", None, None))
        handler.close()
        assert "second" in (tmp_path / "rot.log").read_text()
        assert "first" in (tmp_path / "rot.log.1").read_text()

    def test_no_backup_count_zero(self, tmp_path):
        handler = _handler(tmp_path, max_bytes=1024, backups=0)
        logger = logging.getLogger(f"rot-zero-{id(handler)}")
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        logger.propagate = False
        try:
            for i in range(100):
                logger.info("y" * 60)
        finally:
            logger.removeHandler(handler)
            handler.close()
        assert (tmp_path / "rot.log").exists()
        assert not (tmp_path / "rot.log.1").exists()

    def test_two_processes_can_share_one_file(self, tmp_path):
        """The gunicorn shape: two writers, small files, forced rotations.

        With the stock RotatingFileHandler the loser of a rollover raises
        FileNotFoundError; here every child must exit cleanly, every retained
        line must be intact, and no id may be duplicated. Spawn (not fork) so
        the test does not trip Python's fork-in-a-threaded-process deprecation:
        the children only need the path, not this process's module state.
        """
        ctx = multiprocessing.get_context("spawn")
        path = str(tmp_path / "shared.log")

        procs = [ctx.Process(target=_rotation_writer, args=(path, f"p{i}"))
                 for i in range(2)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=60)
        assert all(p.exitcode == 0 for p in procs), [p.exitcode for p in procs]
        assert (tmp_path / "shared.log").exists()

        files = sorted(tmp_path.glob("shared.log*")) + sorted(tmp_path.glob("shared.log.[0-9]*"))
        lines = [ln for f in set(files) if f.suffix != ".lock"
                 for ln in f.read_text().splitlines()]
        assert "p0" in "".join(lines) and "p1" in "".join(lines)
        assert (tmp_path / "shared.log.1").exists(), "no rollover occurred"
        # Torn/interleaved writes would show up as lines that do not match the
        # formatter, and a stale-descriptor write would duplicate a record.
        pattern = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d INFO\s+p[01] \d{4} z{30}$")
        assert all(pattern.match(ln) for ln in lines), [ln for ln in lines if not pattern.match(ln)][:3]
        assert len(set(lines)) == len(lines), "duplicate log records"
        assert len(lines) == 600, f"both writers' 600 records must survive, kept {len(lines)}"

    def test_rotation_lock_file_is_private(self, tmp_path):
        handler = _handler(tmp_path, max_bytes=1024)
        record = logging.LogRecord("t", logging.INFO, __file__, 0, "x" * 200, None, None)
        for _ in range(12):  # enough to force at least one rollover
            handler.emit(record)
        handler.close()
        lock = tmp_path / "rot.log.lock"
        assert lock.exists(), "rollover did not take the lock"
        assert lock.stat().st_mode & 0o777 == 0o600


# ── O7: configuration ──────────────────────────────────────────────

class TestLogConfiguration:
    def test_level_from_env(self, monkeypatch):
        monkeypatch.setenv("STATUS_LOG_LEVEL", "debug")
        assert ls.log_level() == logging.DEBUG

    def test_garbage_level_falls_back_to_info(self, monkeypatch):
        monkeypatch.setenv("STATUS_LOG_LEVEL", "chatty")
        assert ls.log_level() == logging.INFO

    def test_unset_level_is_info(self, monkeypatch):
        monkeypatch.delenv("STATUS_LOG_LEVEL", raising=False)
        assert ls.log_level() == logging.INFO

    def test_size_and_backups_from_env(self, monkeypatch):
        monkeypatch.setenv("STATUS_LOG_MAX_BYTES", "2048")
        monkeypatch.setenv("STATUS_LOG_BACKUPS", "7")
        assert ls.log_max_bytes() == 2048
        assert ls.log_backups() == 7

    def test_invalid_size_falls_back(self, monkeypatch):
        monkeypatch.setenv("STATUS_LOG_MAX_BYTES", "-1")
        assert ls.log_max_bytes() == ls.DEFAULT_MAX_BYTES

    def test_init_logging_repoints_handlers(self, tmp_path, monkeypatch):
        """A re-init (worker fork, test isolation) must move the file, not keep
        the old descriptor open."""
        monkeypatch.setattr(ls, "get_base_dir", lambda: tmp_path)
        ls.init_logging()
        try:
            handlers = [h for h in logging.getLogger("statuspage.access").handlers
                        if getattr(h, "_smp_managed", False)]
            assert handlers, "no managed handler after init_logging"
            assert str(handlers[0].baseFilename).startswith(str(tmp_path))
        finally:
            monkeypatch.undo()
            ls.init_logging()
