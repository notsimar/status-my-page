"""Configuration management for status-my-page.

Handles loading, saving, and backup rotation of config.yaml.

Migration consolidation:
  The ``_base`` section migration logic that previously lived in duplicate across
  ``_save_section``, ``_save_healthchecks``, ``_save_slack``, and ``_save_settings``
  has been consolidated into two helper functions:

  - ``_migrate_config_section(cfg)``  — moves ``admin``/``server`` into ``_base``
  - ``_write_config_atomic(path, cfg)``  — atomic write with permission guard

  All save functions now call these single sources of truth, ensuring consistent
  behaviour and making the migration path one-directional (after first write,
  admin/server always go under ``_base``).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import threading
from pathlib import Path

import yaml

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX hosts degrade to in-process locking
    fcntl = None

from constants import (
    NUM_CONFIG_BACKUPS,
    CONFIG_FILENAME,
    ARCHIVE_DIR_NAME,
    INSTANCE_DIR_NAME,
    DB_FILENAME,
)

# ── Configuration migration helpers ──────────────────────────────────────

def _migrate_config_section(cfg: dict) -> dict:
    """Ensure ``admin``/``server`` sections live under ``_base``.

    This consolidates migration logic that previously lived in duplicate across
    ``_save_section``, ``_save_healthchecks``, ``_save_slack``, and ``_save_settings``.

    Returns a *new* dict; the caller is responsible for writing it back
    atomically.

    Migration rules
    ---------------
    * If ``admin`` or ``server`` appear at the top level **and** not under
      ``_base``, move them into ``_base``.
    * If they already exist under ``_base``, keep them there (do not duplicate).
    * All other top-level keys are preserved as-is.
    """
    if not isinstance(cfg, dict):
        return {"items": [], "_base": {}, "admin": {}, "server": {}}

    result = dict(cfg)
    result.setdefault("_base", {})

    for key in ("admin", "server"):
        if key in result and key not in result.get("_base", {}):
            result.setdefault("_base", {})[key] = result.pop(key, {})

    return result


def _write_config_atomic(path: Path, cfg: dict) -> None:
    """Write ``cfg`` to ``path`` using tempfile + os.replace for atomicity.

    The written file mirrors what ``yaml.dump`` produces with
    ``default_flow_style=False, sort_keys=False`` so round-trips are lossless.
    Also reasserts 0600 permissions on the written file.

    Rotates config backups (config.yaml.bak1..bakN) BEFORE overwriting so the
    previous version survives. Callers must hold ``_CONFIG_LOCK`` (required
    by ``_rotate_backups`` — its file ops race with other saves otherwise).
    """
    import stat as _stat
    import tempfile

    _rotate_backups()

    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".config_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            yaml.dump(cfg, fh, default_flow_style=False, sort_keys=False)
        os.replace(tmp_path, str(path))
        # Reassert 0600 on the written file (rename preserves mode, but
        # installs predating this fix may have 0644 files).
        try:
            path.chmod(_stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            pass
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# ── Module-level config path (set by init_config_paths) ──────────────────

CONFIG_PATH: Path | None = None
BASE_DIR: Path | None = None
DB_PATH: Path | None = None
ARCHIVES_DIR: Path | None = None
STATIC_DIR: Path | None = None

# Config cache
_cfg_cache: dict | None = None
_ITEM_NAMES: list[str] = []
_CFG_ADMIN_USER = "admin"
_SERVER_HOST = "0.0.0.0"
_SERVER_PORT = 8920
_SECRET_KEY_ENV = "STATUS_SECRET_KEY"
_LOGO_PATH: str | None = None

_CONFIG_LOCK = threading.Lock()

# ── Cross-process config write lock ─────────────────────────────────────
#
# _CONFIG_LOCK only serialises *threads in one process*. The shipped command is
# ``gunicorn --workers 2 --threads 4``, so two workers can each read
# config.yaml, mutate their own snapshot and write it back — the last writer
# wins and the other worker's change is silently lost. That was measured, not
# theorised: 10 concurrent healthcheck creates per round lost 1–3 entries per
# round while every request returned 200.
#
# This exclusive flock closes the window for a whole read-modify-save sequence:
# callers that take it around both the read and the save are serialised across
# processes, so nobody can save a snapshot another worker has already replaced.
# Mirrors the advisory lock the healthcheck worker already uses.

_config_lock_state = threading.local()


def _resolve_config_path(base_dir: Path) -> Path:
    """Resolve config.yaml path, honouring ``STATUS_CONFIG_PATH`` (D5).

    Unset → ``<base_dir>/config.yaml`` (classic layout). A relative override is
    resolved against ``base_dir``; an absolute one is used as-is. Docker sets
    it to ``/app/instance/config.yaml`` so the config lives in the mounted
    data volume and survives container replacement.
    """
    override = os.environ.get("STATUS_CONFIG_PATH", "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            path = base_dir / path
        return path
    return base_dir / CONFIG_FILENAME


def _config_file_lock_path() -> Path | None:
    if CONFIG_PATH is not None:
        return CONFIG_PATH.parent / ".config.lock"
    if BASE_DIR is None:
        return None
    return BASE_DIR / INSTANCE_DIR_NAME / ".config.lock"


@contextlib.contextmanager
def config_write_lock():
    """Cross-process advisory lock for config read-modify-save sequences.

    Re-entrant per thread: a nested caller reuses the already-held descriptor,
    because a second ``flock`` on a fresh descriptor conflicts even inside one
    process. Acquire order is always ``_CONFIG_LOCK`` (or
    ``HEALTHCHECKS_CFG_LOCK``) first, then this lock — never the reverse.

    Degrades to a no-op when ``fcntl`` or the paths are unavailable rather than
    failing the write: an unlocked save is the behaviour this replaced, and a
    status page that cannot persist a toggle is worse than one that can race.
    """
    depth = getattr(_config_lock_state, "depth", 0)
    if depth:
        _config_lock_state.depth = depth + 1
        try:
            yield
        finally:
            _config_lock_state.depth -= 1
        return

    fd = None
    path = _config_file_lock_path()
    if fcntl is not None and path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            fd = None
    _config_lock_state.depth = 1
    try:
        yield
    finally:
        _config_lock_state.depth = 0
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def init_config_paths(base_dir: Path) -> None:
    """Initialize module-level paths. Call once at startup."""
    global CONFIG_PATH, BASE_DIR, DB_PATH, ARCHIVES_DIR, STATIC_DIR
    BASE_DIR = base_dir
    CONFIG_PATH = _resolve_config_path(BASE_DIR)
    DB_PATH = BASE_DIR / INSTANCE_DIR_NAME / DB_FILENAME
    ARCHIVES_DIR = BASE_DIR / ARCHIVE_DIR_NAME
    STATIC_DIR = BASE_DIR / "static"
    _load_config_uncached()


def _read_section(cfg: dict, key: str) -> dict:
    """Return a config section, searching the top level first, then ``_base``.

    ``_save_runtime`` restructures config by moving ``admin``/``server`` under
    ``_base`` on the first mutation. Before that restructure those sections sit
    at the top level. Searching both keeps the getters working in either format,
    so the admin identity and server settings survive a save (without this, a
    non-default admin username silently stops working after the first mutation).

    .. note:: After the first save via ``_save_section``/``_save_healthchecks`` etc.,
       the config will be in ``_base`` format and these dual-search getters will
       still work correctly because the migration logic ensures ``_base`` always
       contains the admin/server data.
    """
    val = cfg.get(key)
    if isinstance(val, dict) and val:
        return val
    base = cfg.get("_base")
    if isinstance(base, dict) and isinstance(base.get(key), dict):
        return base[key]
    return {}


def _load_config_uncached() -> dict:
    """Load config.yaml without caching. Used at startup."""
    global _cfg_cache, _ITEM_NAMES, _CFG_ADMIN_USER, _SERVER_HOST, _SERVER_PORT, _SECRET_KEY_ENV, _LOGO_PATH
    if CONFIG_PATH is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    try:
        with open(CONFIG_PATH) as f:
            _cfg_cache = yaml.safe_load(f)
    except FileNotFoundError:
        _cfg_cache = {}
    if _cfg_cache is None:
        _cfg_cache = {}

    _ITEM_NAMES = _cfg_cache.get("items", [])
    admin_sec = _read_section(_cfg_cache, "admin")
    server_sec = _read_section(_cfg_cache, "server")
    # STATUS_ADMIN_USER env var overrides the config value (documented
    # deployment hook; a non-default username would have no runtime
    # override otherwise). Blank/unset falls back to config.
    env_admin_user = os.environ.get("STATUS_ADMIN_USER", "").strip()
    _CFG_ADMIN_USER = env_admin_user or str(admin_sec.get("user", "admin")).strip() or "admin"
    _SERVER_HOST = server_sec.get("host", "0.0.0.0")
    _SERVER_PORT = server_sec.get("port", 8920)
    _SECRET_KEY_ENV = server_sec.get("secret_key_env", "STATUS_SECRET_KEY")
    _LOGO_PATH = _cfg_cache.get("logo", {}).get("path")
    return _cfg_cache


def load_config() -> dict:
    """Return config (always reads from disk to reflect changes)."""
    return _load_config_uncached()


def reload_config() -> dict:
    """Force reload config from disk (alias for load_config)."""
    return _load_config_uncached()


# ── Public accessors ────────────────────────────────────────────────


def get_item_names() -> list[str]:
    return _ITEM_NAMES


def get_admin_user() -> str:
    return _CFG_ADMIN_USER


def get_server_host() -> str:
    return _SERVER_HOST


def get_server_port() -> int:
    return _SERVER_PORT


def get_secret_key_env() -> str:
    return _SECRET_KEY_ENV


def get_base_dir() -> Path:
    if BASE_DIR is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    return BASE_DIR


def get_config_path() -> Path:
    if CONFIG_PATH is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    return CONFIG_PATH


def get_db_path() -> Path:
    if DB_PATH is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    return DB_PATH


def get_archives_dir() -> Path:
    if ARCHIVES_DIR is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    return ARCHIVES_DIR


def get_static_dir() -> Path:
    if STATIC_DIR is None:
        raise RuntimeError("Config paths not initialized. Call init_config_paths() first.")
    return STATIC_DIR


def _resolve_logo_rel() -> str | None:
    """Normalize ``logo.path`` to a static-dir-relative path, or None.

    Shared guard for both the URL and local-path resolvers: rejects empty
    values and any ``..`` traversal; accepts ``/static/x`` or ``static/x``
    input. Single source of truth so the two resolvers can't drift.
    """
    if not _LOGO_PATH:
        return None
    rel = str(_LOGO_PATH).strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return None
    if rel.startswith("static/"):
        rel = rel[len("static/"):]
    return rel


DEFAULT_PAGE_TITLE = "Application Status"


def get_page_title() -> str:
    """Configured page title (`title:` in config.yaml), default 'Application Status'.

    Top-level ``title`` wins; ``_base.title`` is accepted for the migrated
    layout. Non-strings are ignored, control characters stripped and the
    result capped at 200 characters so it is safe in HTML/log contexts.
    """
    cfg = load_config() or {}
    raw = cfg.get("title") if isinstance(cfg, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        base = cfg.get("_base") if isinstance(cfg, dict) else None
        raw = base.get("title") if isinstance(base, dict) else None
    if not isinstance(raw, str):
        return DEFAULT_PAGE_TITLE
    cleaned = "".join(ch for ch in raw if ch >= " " and ch != "\x7f").strip()[:200]
    return cleaned or DEFAULT_PAGE_TITLE


def get_logo_url() -> str:
    """Return the public URL for the configured logo, or "" if not configured.

    ``logo.path`` in config.yaml may be given as a path relative to the
    static dir (``logos/my-logo.png``) or as a full URL (``/static/my-logo.png``);
    both normalize to ``/static/...``. Traversal (``..``) or empty values
    refuse to resolve — an attacker-controlled ``logo.path`` must not be able
    to point the page at another path on the static server.
    """
    rel = _resolve_logo_rel()
    return f"/static/{rel}" if rel else ""


def get_logo_local_path() -> Path | None:
    """Absolute filesystem path of the configured logo, or None.

    Single source of truth for resolving ``logo.path`` to a real file: it must
    exist, be non-empty, and (after any ``static/`` prefix is stripped) stay
    within the static dir with no ``..`` traversal. The static-HTML exporter
    uses this to inline the logo as a data URI.
    """
    if STATIC_DIR is None:
        return None
    rel = _resolve_logo_rel()
    if rel is None:
        return None
    candidate = (STATIC_DIR / rel).resolve()
    # Containment + existence checks
    try:
        static_root = STATIC_DIR.resolve()
        within_static = static_root in candidate.parents or candidate.parent == static_root
    except (OSError, RuntimeError):
        within_static = False
    if not within_static:
        return None
    if not candidate.is_file() or candidate.stat().st_size == 0:
        return None
    return candidate


# ── YAML runtime persistence ───────────────────────────────────────────

def _rotate_backups() -> None:
    """Rotate backup files: current → bak1, bak1→bak2, ..., bakN-1→bakN.

    Preserves the last N versions of config.yaml on disk so you can recover
    from bad automation or accidental changes. All file ops run under the
    _CONFIG_LOCK (held by callers) for thread safety.
    """
    if CONFIG_PATH is None:
        return
    cfg_base = CONFIG_PATH
    if not cfg_base.exists():
        return

    backup_dir = cfg_base.parent

    # 1. Delete oldest rotation candidate (beyond retention count)
    oldest = backup_dir / f"{cfg_base.name}.bak{NUM_CONFIG_BACKUPS}"
    if oldest.exists():
        oldest.unlink()

    # 2. Shift existing backups upward: bak4→bak5, bak3→bak4, …, bak1→bak2
    for i in range(NUM_CONFIG_BACKUPS - 1, 0, -1):
        src = backup_dir / f"{cfg_base.name}.bak{i}"
        dst = backup_dir / f"{cfg_base.name}.bak{i + 1}"
        if src.exists():
            src.rename(dst)

    # 3. Save current config.yaml as bak1 (before the new write overwrites it)
    bak1 = backup_dir / f"{cfg_base.name}.bak1"
    shutil.copy2(str(cfg_base), str(bak1))

    # 4. Backups mirror the live config, which can hold secrets (admin hash
    #    via inline YAML on some deployments); never leave them world-read-
    #    able. Reassert 0600 on every rotated copy (rename preserves mode,
    #    but installs predating this fix may have 0644 files).
    import stat as _stat
    for bak in sorted(backup_dir.glob(f"{cfg_base.name}.bak*")):
        try:
            bak.chmod(_stat.S_IRUSR | _stat.S_IWUSR)  # 0600
        except OSError:
            pass


def _load_runtime() -> dict:
    """Return empty dict (runtime state is maintained in SQLite database)."""
    return {}


def _save_runtime(data: dict) -> None:
    """No-op: config.yaml is read-only input, runtime state is maintained in DB."""
    pass


# ── Healthchecks config persistence ────────────────────────────────────

# Guards load-modify-save sequences on the healthchecks section. The save
# itself is locked by _CONFIG_LOCK, but callers that read-then-write need
# this outer lock so concurrent admin requests can't lose updates.
HEALTHCHECKS_CFG_LOCK = threading.Lock()


def _load_healthchecks() -> dict:
    """Return raw healthchecks dict from config.yaml (no parsing/sanitisation)."""
    data = load_config()
    return data.get("healthchecks", {}) or {}


def _save_healthchecks(healthchecks: dict) -> None:
    """Atomically write healthchecks section into config.yaml with backup rotation.

    Uses the central ``_migrate_config_section`` + ``_write_config_atomic`` helpers
    so admin/server migration lives in one place and is consistent across all
    save operations.
    """
    with _CONFIG_LOCK, config_write_lock():
        # 1. Read current config FIRST (consistent snapshot before any file ops)
        cfg_data = load_config()
        if not isinstance(cfg_data, dict):
            cfg_data = {"items": list(_ITEM_NAMES), "_base": {}}

        # 2. Apply migration (moves admin/server into _base if needed)
        cfg_data = _migrate_config_section(cfg_data)

        # 3. Apply healthchecks data
        cfg_data["healthchecks"] = healthchecks

        # 4. Persist using central atomic write (includes backup rotation)
        _write_config_atomic(CONFIG_PATH, cfg_data)


def _load_settings() -> dict:
    """Return raw settings section from config.yaml ({} when absent)."""
    data = load_config()
    sec = data.get("settings")
    return sec if isinstance(sec, dict) else {}


def _save_slack(slack: dict) -> None:
    """Atomically write slack section into config.yaml with backup rotation.

    Uses the central migration + atomic write helpers.
    """
    _save_section("slack", slack)


def history_enabled() -> bool:
    """Whether the per-service history timeline is exposed (default: off).

    Read on every call so an admin toggle from another browser tab or a
    direct config.yaml edit takes effect without a restart. Opt-in via
    ``settings: {history_enabled: true}`` in config.yaml or the admin UI.
    """
    return bool(_load_settings().get("history_enabled", False))


def healthchecks_enabled() -> bool:
    """Whether automated background healthchecking is enabled (default: true).

    Read dynamically by the worker loop or endpoints. Opt-out via
    ``settings: {healthchecks_enabled: false}`` in config.yaml or the admin UI.
    """
    return bool(_load_settings().get("healthchecks_enabled", True))


def _save_section(section: str, section_data: dict) -> None:
    """Atomically rewrite one top-level config.yaml section (backup rotation).

    Uses the central ``_migrate_config_section`` + ``_write_config_atomic`` helpers
    so admin/server are always moved into ``_base`` on the first write.
    """
    with _CONFIG_LOCK, config_write_lock():
        cfg_data = load_config()
        if not isinstance(cfg_data, dict):
            cfg_data = {"items": list(_ITEM_NAMES), "_base": {}}

        # Migrate admin/server into _base using central helper
        cfg_data = _migrate_config_section(cfg_data)

        cfg_data[section] = section_data

        # Persist using central atomic write (includes backup rotation)
        _write_config_atomic(CONFIG_PATH, cfg_data)

        # Refresh in-memory logo cache if config changed
        global _LOGO_PATH
        _LOGO_PATH = cfg_data.get("logo", {}).get("path")


def _save_settings(settings: dict) -> None:
    """Atomically write settings section into config.yaml with backup rotation."""
    _save_section("settings", settings)


def _save_notifications(notify: dict) -> None:
    """Atomically write the notifications section (webhook + email relay).

    The relay password lands in config.yaml, which ``_write_config_atomic``
    always chmods to 0600 — the same protection the admin password hash
    relies on. It is never written to logs or returned by the API.
    """
    _save_section("notifications", notify)


def _save_publishing(publishing: dict) -> None:
    """Atomically write the publishing section (Phase 1 publisher)."""
    _save_section("publishing", publishing)


def admin_only() -> bool:
    """Whether anonymous reads are locked behind login (Phase 1 P7).

    ``settings.admin_only`` — shipped true in new installs' default
    config.yaml; existing installs opt in. Default false when the key is
    absent so upgrades keep their current public behaviour.
    """
    return bool(_load_settings().get("admin_only", False))