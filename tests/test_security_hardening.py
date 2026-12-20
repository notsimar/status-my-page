#!/usr/bin/env python3
"""Security hardening tests: request-body limits and secret file permissions.

Covers the two findings from the 2026-12-20 security review:

  M-1  No request body cap -> an unauthenticated POST /login with a multi-MB
       payload was buffered into memory (memory-exhaustion DoS). Flask's
       MAX_CONTENT_LENGTH now rejects it before the view runs, and 413 is
       returned as JSON so API clients can report it sensibly.

  M-3  .env / .env.local were world-readable in the working checkout while
       holding STATUS_ADMIN_PASS_HASH and STATUS_SECRET_KEY. The setup scripts
       already chmod 0600; this suite pins the invariant so a stale checkout is
       caught rather than assumed fine.
"""

import json
import os
import stat

import pytest

import constants as _consts
import app as app_obj


def _a_live_item_id(client) -> int:
    """Resolve an existing item id instead of hardcoding one.

    The suite shares a session-scoped DB and other modules delete items (D7),
    so AUTOINCREMENT ids are not stable across the run — a hardcoded id makes
    these tests pass alone and fail in the suite.
    """
    r = client.get("/api/status")
    assert r.status_code == 200
    items = r.get_json()
    assert items, "no seeded items to target"
    return items[0]["id"]


# ─── M-1: request body limit ──────────────────────────────────────

class TestRequestBodyLimit:

    def test_limit_is_configured(self):
        """The cap must be applied at app-config level, before any view runs."""
        assert app_obj.app.config.get("MAX_CONTENT_LENGTH") == _consts.MAX_REQUEST_BYTES

    def test_limit_is_sane(self):
        """Big enough for real payloads, small enough to bound memory."""
        assert 64 * 1024 <= _consts.MAX_REQUEST_BYTES <= 16 * 1024 * 1024

    def test_oversized_unauthenticated_login_rejected(self, client):
        """The pre-auth DoS path: huge body to /login must be refused, not parsed."""
        payload = b'{"user":"admin","pass":"' + b"A" * (2 * _consts.MAX_REQUEST_BYTES) + b'"}'
        r = client.post("/login", data=payload, content_type="application/json")
        assert r.status_code == 413

    def test_oversized_admin_mutation_rejected(self, admin, token):
        """The authenticated path is capped too (defence in depth)."""
        item_id = _a_live_item_id(admin)
        payload = b'{"notes":"' + b"B" * (2 * _consts.MAX_REQUEST_BYTES) + b'"}'
        r = admin.post(f"/api/notes/{item_id}", data=payload,
                       content_type="application/json",
                       headers={"X-CSRF-Token": token})
        assert r.status_code == 413

    def test_413_is_json_not_html(self, client):
        """A raw HTML error page breaks API clients ('unexpected token <')."""
        payload = b'{"x":"' + b"C" * (2 * _consts.MAX_REQUEST_BYTES) + b'"}'
        r = client.post("/login", data=payload, content_type="application/json")
        assert r.status_code == 413
        assert r.is_json, f"expected JSON, got {r.content_type}"
        body = r.get_json()
        assert "error" in body
        assert body.get("limit_bytes") == _consts.MAX_REQUEST_BYTES

    def test_body_under_limit_is_not_413(self, client):
        """Boundary sanity: a legitimate-size body must reach the view.

        It fails auth (401), which proves the request was processed rather than
        rejected by the cap.
        """
        payload = json.dumps({"user": "admin", "pass": "wrong"}).encode()
        assert len(payload) < _consts.MAX_REQUEST_BYTES
        r = client.post("/login", data=payload, content_type="application/json")
        assert r.status_code in (401, 403), r.status_code

    def test_normal_mutations_unaffected(self, admin, token):
        """The cap must not interfere with ordinary admin writes."""
        item_id = _a_live_item_id(admin)
        r = admin.post(f"/api/notes/{item_id}", json={"notes": "under the limit"},
                       headers={"X-CSRF-Token": token})
        assert r.status_code == 200


# ─── M-3: secret file permissions ─────────────────────────────────

class TestSecretFilePermissions:
    """Guards the deployment invariant that secret files are owner-only.

    Resolved relative to the repository root so it inspects the same files the
    running app would load, not an arbitrary CWD.
    """

    ENV_FILES = (".env", ".env.local")

    @pytest.mark.parametrize("name", ENV_FILES)
    def test_env_files_are_owner_only(self, name):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name)
        if not os.path.exists(path):
            pytest.skip(f"{name} not present in this checkout")
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode & 0o077 == 0, (
            f"{name} is {oct(mode)} — group/other can read secrets "
            f"(STATUS_ADMIN_PASS_HASH, STATUS_SECRET_KEY); expected 0600"
        )

    def test_secret_key_file_is_owner_only(self):
        """instance/.secret_key signs sessions; it must never be world-readable."""
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "instance", ".secret_key")
        if not os.path.exists(path):
            pytest.skip("instance/.secret_key not present (fresh checkout)")
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode & 0o077 == 0, f".secret_key is {oct(mode)}; expected 0600"
