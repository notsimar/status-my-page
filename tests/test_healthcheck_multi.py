#!/usr/bin/env python3
"""Multiple healthchecks per service, and the aggregation that makes it safe.

Previously several checks *could* point at one service (only check names had to
be unique), but each check wrote the service status itself — last writer won, so
a passing check silently masked a failing one. The service status is now the
aggregate of its checks: worst known state wins.

Covers:
  aggregate_service_status   — pure worst-of logic, incl. unknown inputs
  masking regression         — red + green must stay red, in either order
  degraded precedence        — degraded + green -> degraded
  cross-interval state       — a check that ran earlier still counts later
  unprobed checks            — contribute no opinion (never force green)
  removed checks             — stop pinning the aggregate
  single-check compatibility — one check behaves exactly as before
  one write per service      — N checks on one service = 1 status write/cycle
"""

import sqlite3

import pytest

import statuspage.config as _cfg
import healthcheck as _hc
from statuspage._healthcheck_impl import aggregate_service_status


def _check(service: str, retries: int = 1) -> dict:
    return {"type": "curl", "url": "http://example.invalid/h", "service": service,
            "interval": 60, "timeout": 5, "retries": retries, "healthy_codes": {200}}


@pytest.fixture()
def probe(monkeypatch):
    """Stub _probe_result; the test declares each check's outcome by name."""
    outcomes: dict[str, tuple[bool, str | None]] = {}
    calls: list[str] = []

    def fake(name, hc):
        healthy, immediate = outcomes.get(name, (True, None))
        calls.append(name)
        return {"name": name, "svc_name": hc.get("service") or name,
                "is_healthy": healthy, "check_info": "stub",
                "immediate_status": immediate,
                "sample": {"check_type": "curl", "started_at": "2026-01-01T00:00:00.000000Z",
                           "latency_ms": 1.0, "ok": healthy, "error_class": "",
                           "http_code": 200, "nbytes": 1, "budget_ratio": 0.1}}

    monkeypatch.setattr(_hc, "_probe_result", fake)

    class Probe:
        set = staticmethod(lambda name, healthy, immediate=None: outcomes.__setitem__(name, (healthy, immediate)))
        calls = staticmethod(lambda: list(calls))
        outcome_map = outcomes
    return Probe


@pytest.fixture()
def writes(monkeypatch):
    """Record service-status writes instead of hitting the DB."""
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(_hc, "_set_health_status",
                        lambda svc, status: recorded.append((svc, status)))
    return recorded


def _cycle(checks, state, fail=None):
    fail = fail if fail is not None else {}
    nxt = {name: 0.0 for name in checks}
    _hc._run_due_checks(checks, list(checks), fail, nxt, state)
    return state


# ─── Pure aggregation logic ───────────────────────────────────────

class TestAggregate:

    def test_empty_means_no_opinion(self):
        assert aggregate_service_status([]) is None

    def test_all_green(self):
        assert aggregate_service_status(["green", "green"]) == "green"

    def test_any_degraded(self):
        assert aggregate_service_status(["green", "degraded"]) == "degraded"
        assert aggregate_service_status(["degraded", "green"]) == "degraded"

    def test_any_red_wins(self):
        assert aggregate_service_status(["red", "green"]) == "red"
        assert aggregate_service_status(["green", "red"]) == "red"
        assert aggregate_service_status(["red", "degraded"]) == "red"

    def test_unknown_values_ignored(self):
        assert aggregate_service_status(["green", "", None, "bogus"]) == "green"

    def test_only_unknown_is_none(self):
        assert aggregate_service_status(["", None]) is None

    def test_single_value(self):
        assert aggregate_service_status(["degraded"]) == "degraded"


# ─── Behaviour through the real cycle path ───────────────────────

class TestMultipleChecksPerService:

    def test_two_green_checks_write_green_once(self, A, probe, writes):
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        _cycle(checks, {})
        assert writes == [("SvcA", "green")]

    def test_degraded_check_downgrades_service(self, A, probe, writes):
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        probe.set("web-a", True)
        probe.set("web-b", False)          # 1 failure, retries=1 -> degraded
        _cycle(checks, {})
        assert writes == [("SvcA", "degraded")]

    def test_red_check_cannot_be_masked_by_green(self, A, probe, writes):
        """The original bug: a passing check overwrote a failing one."""
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        state, fail = {}, {}
        probe.set("web-a", True)
        probe.set("web-b", False)
        for _ in range(3):                 # retries=1 -> red at 3 failures
            _hc._run_due_checks(checks, list(checks), fail,
                                {n: 0.0 for n in checks}, state)
        assert state["web-b"] == "red"
        assert writes[-1] == ("SvcA", "red")

    def test_red_wins_regardless_of_order(self, A, probe, writes):
        """Order must not matter — no 'last writer wins'."""
        for order in ({"web-a": True, "web-b": False}, {"web-a": False, "web-b": True}):
            writes.clear()
            checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
            state, fail = {}, {}
            for name, healthy in order.items():
                probe.set(name, healthy)
            for _ in range(3):
                _hc._run_due_checks(checks, list(checks), fail,
                                    {n: 0.0 for n in checks}, state)
            assert writes[-1] == ("SvcA", "red"), order

    def test_immediate_degraded_status_contributes(self, A, probe, writes):
        """A degraded_keyword hit (direct status) still feeds the aggregate."""
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        probe.set("web-a", True)
        probe.set("web-b", False, immediate="degraded")
        _cycle(checks, {})
        assert writes == [("SvcA", "degraded")]

    def test_unprobed_check_contributes_nothing(self, A, probe, writes):
        """A check that has never run must not assert health."""
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        probe.set("web-a", True)
        # only web-a is due this cycle
        state, fail = {}, {}
        _hc._run_due_checks(checks, ["web-a"], fail, {"web-a": 0.0}, state)
        assert writes == [("SvcA", "green")]
        assert "web-b" not in state

    def test_previous_cycle_state_still_counts(self, A, probe, writes):
        """Checks on different intervals: an earlier red must persist."""
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        state, fail = {}, {}
        probe.set("web-a", True)
        probe.set("web-b", False)
        for _ in range(3):                       # web-b goes red
            _hc._run_due_checks(checks, list(checks), fail,
                                {n: 0.0 for n in checks}, state)
        writes.clear()
        _hc._run_due_checks(checks, ["web-a"], fail, {"web-a": 0.0}, state)
        assert writes == [("SvcA", "red")], "web-b's red must still dominate"

    def test_removed_check_stops_pinning(self, A, probe, writes):
        """Deleting the red check must let the service recover."""
        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        state, fail = {}, {}
        probe.set("web-a", True)
        probe.set("web-b", False)
        for _ in range(3):
            _hc._run_due_checks(checks, list(checks), fail,
                                {n: 0.0 for n in checks}, state)
        writes.clear()
        remaining = {"web-a": _check("SvcA")}      # web-b deleted
        state.pop("web-b", None)                   # worker prunes removed checks
        _hc._run_due_checks(remaining, ["web-a"], fail, {"web-a": 0.0}, state)
        assert writes == [("SvcA", "green")]

    def test_checks_for_different_services_stay_independent(self, A, probe, writes):
        checks = {"a1": _check("SvcA"), "b1": _check("SvcB")}
        probe.set("a1", True)
        probe.set("b1", False)
        _cycle(checks, {})
        assert ("SvcA", "green") in writes
        assert ("SvcB", "degraded") in writes

    def test_single_check_unchanged(self, A, probe, writes):
        """Backwards compatibility: one check behaves as it always did."""
        checks = {"only": _check("SvcA")}
        _cycle(checks, {})
        assert writes == [("SvcA", "green")]


# ─── Effects that only show up against the real DB ────────────────

class TestAggregatePersistence:

    def test_one_history_entry_per_service_transition(self, A, probe):
        """N checks changing together must not write N history rows."""
        item_id = _item_id("SvcA")
        before = _history_count(item_id)

        checks = {"web-a": _check("SvcA"), "web-b": _check("SvcA")}
        state, fail = {}, {}
        probe.set("web-a", True)
        probe.set("web-b", True)
        _hc._run_due_checks(checks, list(checks), fail,
                            {n: 0.0 for n in checks}, state)

        after = _history_count(item_id)
        assert after - before <= 1, f"{after - before} history rows for one transition"


def _item_id(name: str) -> int:
    """Return the item's id, creating it if a sibling test deleted it.

    The suite shares one temp DB for the whole session and the MC/DC delete
    tests remove SvcA/SvcB, so asserting "seeded" makes this test pass alone and
    fail in the suite (test review finding F3). Recreating the row keeps the
    test order-independent without weakening what it asserts.
    """
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        row = conn.execute("SELECT id FROM status_items WHERE name=?", (name,)).fetchone()
        if row is not None:
            return row[0]
        cur = conn.execute(
            "INSERT INTO status_items (name, status, position) VALUES (?, 'green', 999)",
            (name,))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _history_count(item_id: int) -> int:
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        return conn.execute("SELECT COUNT(*) FROM status_history WHERE item_id=?",
                            (item_id,)).fetchone()[0]
    finally:
        conn.close()
