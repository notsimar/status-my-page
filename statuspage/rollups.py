"""Daily reliability rollups, uptime history and latency sparklines (Phase 3).

R1: one row per (service, UTC day) in ``daily_rollups``, updated as samples are
recorded and retained for a year — it survives ``healthcheck_samples`` pruning
(24h per check). ``rebuild_day`` recomputes a day from present samples.

R2: ``uptime_history`` returns 30/90-day bar data and uptime percentages.
Days with no samples are ``unknown`` (never counted as up), and days covered by
an active/historical maintenance window for the service are ``maintenance``
(excluded from the percentage).

R3: ``latency_series`` + ``sparkline_svg`` produce an inline SVG trend for the
latency averages; no external assets.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

from constants import (
    DAILY_ROLLUP_RETENTION_DAYS,
    SPARKLINE_DAYS,
    UPTIME_HISTORY_DAYS,
)


def _day_from_iso(value: str) -> str:
    text = str(value or "")
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _cutoff_day(days: int, today: dt.date | None = None) -> str:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    return (today - dt.timedelta(days=days)).isoformat()


def _prune(conn, today: dt.date | None = None) -> None:
    try:
        cutoff = _cutoff_day(DAILY_ROLLUP_RETENTION_DAYS, today)
        conn.execute("DELETE FROM daily_rollups WHERE day < ?", (cutoff,))
    except sqlite3.Error:
        pass


def record_sample(conn, service: str, started_at: str, ok: bool,
                  latency_ms: float | None) -> None:
    """Fold one probe sample into its (service, day) rollup.

    Best-effort: a missing rollup table (ad-hoc test DB) or a numeric oddity
    must never roll back the sample insert or break the healthcheck worker.
    """
    service = (service or "").strip()
    if not service:
        return
    day = _day_from_iso(started_at)
    latency = None
    try:
        if latency_ms is not None:
            latency = max(0.0, float(latency_ms))
    except (TypeError, ValueError):
        latency = None
    ok_int = 1 if ok else 0
    lat_sum = latency or 0.0
    lat_count = 1 if latency is not None else 0
    lat_max = latency or 0.0
    try:
        conn.execute(
            "INSERT INTO daily_rollups (service, day, total, ok, latency_sum, "
            "latency_count, latency_max) VALUES (?, ?, 1, ?, ?, ?, ?) "
            "ON CONFLICT(service, day) DO UPDATE SET "
            "total = total + 1, ok = ok + excluded.ok, "
            "latency_sum = latency_sum + excluded.latency_sum, "
            "latency_count = latency_count + excluded.latency_count, "
            "latency_max = MAX(latency_max, excluded.latency_max)",
            (service, day, ok_int, lat_sum, lat_count, lat_max),
        )
        _prune(conn)
    except sqlite3.Error:
        return


def rebuild_day(conn, day: str) -> list[dict]:
    """Recompute (service, day) rollups from healthcheck_samples for one day."""
    day = _day_from_iso(day)
    rows = conn.execute(
        "SELECT service, COUNT(*) AS total, "
        " COALESCE(SUM(CASE WHEN ok THEN 1 ELSE 0 END), 0) AS ok, "
        " COALESCE(SUM(latency_ms), 0) AS latency_sum, "
        " COUNT(latency_ms) AS latency_count, "
        " COALESCE(MAX(latency_ms), 0) AS latency_max "
        "FROM healthcheck_samples WHERE started_at LIKE ? "
        "AND service != '' GROUP BY service",
        (day + "%",),
    ).fetchall()
    conn.execute("DELETE FROM daily_rollups WHERE day = ?", (day,))
    out = []
    for r in rows:
        conn.execute(
            "INSERT OR REPLACE INTO daily_rollups (service, day, total, ok, "
            "latency_sum, latency_count, latency_max) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (r["service"], day, r["total"], r["ok"], r["latency_sum"],
             r["latency_count"], r["latency_max"]),
        )
        out.append({"service": r["service"], "day": day, "total": r["total"],
                    "ok": r["ok"]})
    _prune(conn)
    return out


def _rollup_row(conn, service: str, day: str) -> dict | None:
    row = conn.execute(
        "SELECT service, day, total, ok, latency_sum, latency_count, latency_max "
        "FROM daily_rollups WHERE service = ? AND day = ?", (service, day)
    ).fetchone()
    if row is None:
        return None
    total = int(row["total"] or 0)
    if total <= 0:
        return None
    ok = int(row["ok"] or 0)
    lcount = int(row["latency_count"] or 0)
    return {
        "service": row["service"],
        "day": row["day"],
        "total": total,
        "ok": ok,
        "uptime_pct": round(ok * 100.0 / total, 2),
        "avg_latency_ms": (round(float(row["latency_sum"]) / lcount, 2)
                           if lcount else None),
        "max_latency_ms": (round(float(row["latency_max"]), 2)
                           if lcount else None),
    }


def _maintenance_days(conn, service: str, start_day: str, end_day: str) -> set[str]:
    """Days in range covered by a maintenance window affecting ``service``."""
    try:
        rows = conn.execute(
            "SELECT starts_at, ends_at, affected_services FROM maintenance_windows"
        ).fetchall()
    except sqlite3.Error:
        return set()
    days: set[str] = set()
    start = dt.date.fromisoformat(start_day)
    end = dt.date.fromisoformat(end_day)
    for row in rows:
        try:
            affected = json.loads(row["affected_services"] or "[]")
        except (TypeError, ValueError):
            affected = []
        if service not in affected:
            continue
        try:
            w_start = dt.datetime.fromisoformat(
                str(row["starts_at"]).replace("Z", "+00:00")).date()
            w_end = dt.datetime.fromisoformat(
                str(row["ends_at"]).replace("Z", "+00:00")).date()
        except ValueError:
            continue
        cur = max(start, w_start)
        last = min(end, w_end)
        while cur <= last:
            days.add(cur.isoformat())
            cur += dt.timedelta(days=1)
    return days


def uptime_history(conn, service: str, days: int = 30,
                   now: dt.datetime | None = None) -> dict:
    """Return day-by-day uptime state + summary for the last ``days`` UTC days."""
    now = now or dt.datetime.now(dt.timezone.utc)
    end_date = now.date()
    start_date = end_date - dt.timedelta(days=days - 1)
    start_day, end_day = start_date.isoformat(), end_date.isoformat()
    maint = _maintenance_days(conn, service, start_day, end_day)
    entries = []
    known = 0
    unknown = 0
    maintenance = 0
    total_samples = 0
    total_ok = 0
    cur = start_date
    while cur <= end_date:
        day = cur.isoformat()
        if day in maint:
            maintenance += 1
            entries.append({"day": day, "state": "maintenance",
                            "uptime_pct": None, "avg_latency_ms": None,
                            "max_latency_ms": None, "total": 0})
        else:
            row = _rollup_row(conn, service, day)
            if row is None:
                unknown += 1
                entries.append({"day": day, "state": "unknown",
                                "uptime_pct": None, "avg_latency_ms": None,
                                "max_latency_ms": None, "total": 0})
            else:
                known += 1
                total_samples += row["total"]
                total_ok += row["ok"]
                if row["uptime_pct"] >= 100.0:
                    state = "up"
                elif row["ok"] == 0:
                    state = "down"
                else:
                    state = "degraded"
                entries.append({"day": day, "state": state,
                                "uptime_pct": row["uptime_pct"],
                                "avg_latency_ms": row["avg_latency_ms"],
                                "max_latency_ms": row["max_latency_ms"],
                                "total": row["total"]})
        cur += dt.timedelta(days=1)
    uptime_pct = (round(total_ok * 100.0 / total_samples, 2)
                  if total_samples else None)
    return {
        "service": service,
        "days": days,
        "entries": entries,
        "uptime_pct": uptime_pct,
        "known_days": known,
        "unknown_days": unknown,
        "maintenance_days": maintenance,
    }


def latency_series(conn, service: str, days: int = SPARKLINE_DAYS,
                   now: dt.datetime | None = None) -> list[dict]:
    """Daily average latency points (with gaps as None) for the sparkline."""
    history = uptime_history(conn, service, days=days, now=now)
    return [{"day": e["day"], "avg_latency_ms": e["avg_latency_ms"],
             "state": e["state"]} for e in history["entries"]]


def sparkline_svg(series: list[dict], width: int = 120, height: int = 28) -> str:
    """Inline SVG polyline of latency averages; gaps are skipped, no externals."""
    values = []
    for point in series or []:
        val = point.get("avg_latency_ms") if isinstance(point, dict) else point
        try:
            values.append(float(val) if val is not None else None)
        except (TypeError, ValueError):
            values.append(None)
    points = []
    present = [v for v in values if v is not None]
    if present:
        lo, hi = min(present), max(present)
        span = (hi - lo) or 1.0
        pad = 2.0
        usable_w = max(1.0, width - 2 * pad)
        usable_h = max(1.0, height - 2 * pad)
        count = len(values)
        for idx, val in enumerate(values):
            if val is None:
                continue
            x = pad + (usable_w * idx / max(1, count - 1))
            y = pad + usable_h - ((val - lo) / span) * usable_h
            points.append(f"{x:.2f},{y:.2f}")
    if not points:
        return ('<svg class="latency-sparkline" xmlns="http://www.w3.org/2000/svg" '
                f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
                'role="img" aria-label="latency trend (no data)"></svg>')
    return (
        '<svg class="latency-sparkline" xmlns="http://www.w3.org/2000/svg" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        'role="img" aria-label="average latency trend">'
        f'<polyline fill="none" stroke="currentColor" stroke-width="1.5" '
        f'points="{" ".join(points)}"/></svg>'
    )


def reliability_for_service(conn, service: str,
                            now: dt.datetime | None = None) -> dict:
    """Uptime histories for R2 + latency sparkline/points for R3."""
    histories = {str(d): uptime_history(conn, service, days=d, now=now)
                 for d in UPTIME_HISTORY_DAYS}
    series = latency_series(conn, service, days=SPARKLINE_DAYS, now=now)
    return {
        "uptime_30": histories.get("30"),
        "uptime_90": histories.get("90"),
        "latency_series": series,
        "latency_svg": sparkline_svg(series),
    }


def set_publish_latency(conn, item_id: int, enabled: bool) -> bool | None:
    """Set the per-service R3 publish flag. Returns None when item missing."""
    row = conn.execute("SELECT id FROM status_items WHERE id = ?",
                       (item_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE status_items SET publish_latency = ? WHERE id = ?",
                 (1 if enabled else 0, item_id))
    conn.commit()
    return True
