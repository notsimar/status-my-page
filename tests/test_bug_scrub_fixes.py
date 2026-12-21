"""Regression tests for the 2026-12-21 bug scrub.

Each test pins a defect that shipped green in the existing suite:

  D_cfg1  config saves lost updates across gunicorn workers (per-process lock only)
  D_cfg2  deleting a status item pruned healthchecks by name, not by `service`
  D_rl1   authenticated GETs consumed the *mutation* rate-limit budget
  D_hc1   a healthcheck named with '/' could be created but never edited/deleted
  D_id1   an id above 2**63-1 returned a 500 HTML page instead of a JSON 4xx
  D_n1    POST /api/notes with no `notes` key erased the note
  D_val1  non-integral port/timeout were silently truncated; `service` was unvalidated
  D_auth1 unauthenticated /logout triggered a Slack outbox flush

The cross-process tests fork, because the whole point is that the in-process
`threading.Lock` does not cover a second worker.
"""

import json
import multiprocessing
import os
import re
import time

import pytest

import statuspage.auth as _auth
import statuspage.config as _cfg


# ── Helpers ────────────────────────────────────────────────────────

def _csrf(client) -> str:
    """Fresh single-use CSRF token (require_admin rotates it per mutation)."""
    html = client.get("/").data.decode()
    m = re.search(r'<meta name="csrf-token" content="([a-f0-9]+)">', html)
    assert m, "no csrf-token meta tag"
    return m.group(1)


def _mutate(client, method: str, url: str, payload: dict | None = None,
            reset_rate: bool = True):
    if reset_rate:
        _auth._mutation_rates.clear()
    headers = {"X-CSRF-Token": _csrf(client)}
    if payload is None:
        return client.open(url, method=method, headers=headers)
    return client.open(url, method=method, json=payload, headers=headers)


@pytest.fixture()
def clean_hc(A):
    """Empty the healthchecks section for the test and restore it afterwards."""
    before = _cfg._load_healthchecks()
    _cfg._save_healthchecks({})
    yield
    _cfg._save_healthchecks(before)


@pytest.fixture()
def tmp_item(admin):
    """Create a throwaway status item and remove it afterwards."""
    name = f"ScrubProbe {os.getpid()}"
    r = _mutate(admin, "POST", "/api/add", {"name": name})
    assert r.status_code == 200, r.data
    item_id = r.get_json()["item"]["id"]
    yield item_id, name
    _mutate(admin, "POST", f"/api/delete/{item_id}")


# ── Cross-process config locking (D_cfg1) ──────────────────────────

def _hold_lock(shared, errors, hold_seconds):
    """Record overlap if a second process is inside config_write_lock()."""
    with _cfg.config_write_lock():
        if shared.value != 0:
            errors.put("overlap")
        shared.value += 1
        time.sleep(hold_seconds)
        shared.value -= 1


def _append_check(name, barrier):
    """Read-modify-save one healthcheck, the way the route does it."""
    barrier.wait()
    with _cfg.config_write_lock():
        hcs = _cfg._load_healthchecks()
        time.sleep(0.05)          # widen the window a stale snapshot would lose
        hcs[name] = {"type": "curl", "url": "http://example.invalid/h"}
        _cfg._save_healthchecks(hcs)


def _mp():
    methods = multiprocessing.get_all_start_methods()
    if "fork" not in methods:  # pragma: no cover - POSIX-only project
        pytest.skip("fork start method unavailable")
    return multiprocessing.get_context("fork")


class TestCrossProcessConfigLock:
    def test_lock_is_exclusive_across_processes(self, A):
        """D_cfg1: config_write_lock must serialise two processes."""
        mp = _mp()
        shared = mp.Value("i", 0)
        errors = mp.Queue()
        procs = [mp.Process(target=_hold_lock, args=(shared, errors, 0.4))
                 for _ in range(2)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=20)
        assert errors.empty(), "two processes held config_write_lock at once"
        assert all(p.exitcode == 0 for p in procs)

    def test_concurrent_saves_keep_every_entry(self, A, clean_hc):
        """D_cfg1: six concurrent read-modify-saves must lose nothing."""
        mp = _mp()
        names = [f"race-{i}" for i in range(6)]
        barrier = mp.Barrier(len(names))
        procs = [mp.Process(target=_append_check, args=(n, barrier)) for n in names]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
        assert all(p.exitcode == 0 for p in procs)

        on_disk = _cfg._load_healthchecks()
        missing = [n for n in names if n not in on_disk]
        assert not missing, f"saves returned OK but were lost: {missing}"


# ── Item deletion vs. linked healthchecks (D_cfg2) ─────────────────

class TestItemDeletePrunesByService:
    def test_linked_check_removed_and_same_named_check_kept(self, admin, clean_hc, tmp_item):
        """D_cfg2: prune by effective target, not by a name coincidence."""
        item_id, name = tmp_item
        assert name not in _cfg._load_healthchecks()

        _cfg._save_healthchecks({
            "linked-check": {"type": "curl", "url": "http://example.invalid/a",
                             "service": name},
            name: {"type": "curl", "url": "http://example.invalid/b",
                   "service": "SomeOtherService"},
            "unrelated": {"type": "curl", "url": "http://example.invalid/c"},
        })

        r = _mutate(admin, "POST", f"/api/delete/{item_id}")
        assert r.status_code == 200

        after = _cfg._load_healthchecks()
        assert "linked-check" not in after, "check linked via `service` was orphaned"
        assert name in after, "check targeting another service was deleted with the item"
        assert "unrelated" in after


# ── Rate-limit accounting (D_rl1) ──────────────────────────────────

class TestReadsDoNotConsumeMutationBudget:
    def test_reads_do_not_lock_out_mutations(self, admin, tmp_item):
        """D_rl1: a poll storm on an admin GET must not 403 the next mutation."""
        item_id, _ = tmp_item
        _auth._mutation_rates.clear()
        codes = {admin.get("/api/metrics").status_code for _ in range(70)}
        assert codes == {200}, f"reads were rate limited: {codes}"

        r = _mutate(admin, "POST", f"/api/toggle/{item_id}")
        assert r.status_code == 200, (r.status_code, r.data[:120])

    def test_mutations_are_still_limited(self, admin, tmp_item, monkeypatch):
        """D_rl1: the budget still applies to writes."""
        item_id, _ = tmp_item
        monkeypatch.setattr(_auth, "MUTATION_MAX", 3)
        _auth._mutation_rates.clear()
        statuses = [_mutate(admin, "POST", f"/api/toggle/{item_id}",
                            reset_rate=False).status_code for _ in range(4)]
        assert statuses[:3] == [200, 200, 200]
        assert statuses[3] == 403


# ── Healthcheck name charset (D_hc1) ───────────────────────────────

class TestHealthcheckNameIsAddressable:
    def test_slash_in_name_is_rejected(self, admin, clean_hc):
        """D_hc1: a name the URL cannot address must not be creatable."""
        r = _mutate(admin, "POST", "/api/healthchecks",
                    {"name": "a/b", "type": "curl", "url": "http://example.invalid/"})
        assert r.status_code == 400, r.data
        assert "/" in r.get_json()["error"]
        assert "a/b" not in _cfg._load_healthchecks()


# ── Out-of-range item ids (D_id1) ──────────────────────────────────

HUGE = str(2 ** 63)  # first id SQLite cannot bind


class TestHugeItemIdIsAClientError:
    @pytest.mark.parametrize("method,url,payload", [
        ("POST", f"/api/toggle/{HUGE}", None),
        ("POST", f"/api/rename/{HUGE}", {"name": "whatever"}),
        ("POST", f"/api/notes/{HUGE}", {"notes": "x"}),
        ("POST", f"/api/delete/{HUGE}", None),
        ("GET", f"/api/history/{HUGE}", None),
        ("POST", f"/api/history/{HUGE}/clear", None),
    ])
    def test_no_500_and_json_body(self, admin, method, url, payload):
        """D_id1: OverflowError used to surface as a 500 HTML page."""
        r = _mutate(admin, method, url, payload)
        assert r.status_code == 404, (r.status_code, r.data[:200])
        if method != "GET":  # the public history read aborts with Flask's 404 page
            assert r.is_json, "error response must stay JSON for API clients"


# ── Notes are not erased by a malformed request (D_n1) ─────────────

class TestNotesRequireTheKey:
    def test_missing_notes_key_is_400_and_keeps_value(self, admin, tmp_item):
        """D_n1: {} used to clear the note silently."""
        item_id, _ = tmp_item
        assert _mutate(admin, "POST", f"/api/notes/{item_id}",
                       {"notes": "keepme"}).status_code == 200

        r = _mutate(admin, "POST", f"/api/notes/{item_id}", {})
        assert r.status_code == 400
        assert "notes" in r.get_json()["error"]

        current = {i["id"]: i["notes"] for i in admin.get("/api/status").get_json()}
        assert current[item_id] == "keepme"

        # Clearing explicitly still works.
        assert _mutate(admin, "POST", f"/api/notes/{item_id}",
                       {"notes": ""}).status_code == 200


# ── Numeric + service validation (D_val1) ──────────────────────────

class TestHealthcheckValidationGaps:
    def test_fractional_port_rejected(self, admin, clean_hc):
        r = _mutate(admin, "POST", "/api/healthchecks",
                    {"name": "frac-port", "type": "tcp", "host": "127.0.0.1", "port": 22.7})
        assert r.status_code == 400
        assert "integer" in r.get_json()["error"]

    def test_fractional_timeout_rejected(self, admin, clean_hc):
        r = _mutate(admin, "POST", "/api/healthchecks",
                    {"name": "frac-timeout", "type": "curl",
                     "url": "http://example.invalid/", "timeout": 2.9})
        assert r.status_code == 400
        assert "integer" in r.get_json()["error"]

    def test_service_name_is_validated(self, admin, clean_hc):
        r = _mutate(admin, "POST", "/api/healthchecks",
                    {"name": "bad-service", "type": "curl",
                     "url": "http://example.invalid/", "service": "<script>x</script>"})
        assert r.status_code == 400
        assert "bad-service" not in _cfg._load_healthchecks()


# ── Anonymous logout must not flush alerts (D_auth1) ───────────────

class TestAnonymousLogout:
    def test_anonymous_logout_does_not_flush(self, A, monkeypatch):
        """D_auth1: /logout is public; it must not trigger outbound delivery."""
        import statuspage.slack as slack_mod

        calls = []
        monkeypatch.setattr(slack_mod, "flush",
                            lambda *a, **k: calls.append(1) or {"sent": 0, "failed": 0,
                                                                "remaining": 0})

        anon = A.app.test_client()
        r = anon.post("/logout")
        assert r.status_code == 200
        assert calls == []

    def test_admin_logout_still_flushes(self, A, admin, monkeypatch):
        import statuspage.slack as slack_mod

        calls = []
        monkeypatch.setattr(slack_mod, "flush",
                            lambda *a, **k: calls.append(1) or {"sent": 0, "failed": 0,
                                                                "remaining": 0})
        r = admin.post("/logout")
        assert r.status_code == 200
        assert calls == [1]
