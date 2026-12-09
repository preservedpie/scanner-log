"""Numbers for the Trends page, all computed here (the page only draws them).

Colours follow the entity, never its rank in the chosen range: the five busiest departments of
all time and five fixed incident categories get the categorical slots, everything else is
"Other" in neutral gray. (Dark-mode categorical slots from the dataviz reference palette,
validated against this app's #11140f surface: adjacent CVD dE >= 10.1, contrast >= 3:1.)
"""
from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta

SLOTS = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b"]
OTHER = "#5d6656"
CATEGORIES = ["ems", "crime", "crash", "traffic", "fire"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
LOCAL_DAY = "date(started_at,'unixepoch','localtime')"


def day_list(days: int, now: float | None = None) -> list[str]:
    today = datetime.fromtimestamp(now or time.time()).date()
    return [(today - timedelta(days=n)).isoformat() for n in range(days - 1, -1, -1)]


def start_of(day: str) -> float:
    return datetime.fromisoformat(day).timestamp()


def stack(days: list[str], counts: dict[tuple[str, str], int], named: list[str]) -> list[dict]:
    """Per-day series for `named` entities (fixed colours) + Other. Pure, unit tested."""
    series = [{"name": n, "color": SLOTS[i], "values": [counts.get((d, n), 0) for d in days]} for i, n in enumerate(named)]
    other = [sum(v for (d2, k), v in counts.items() if d2 == d and k not in named) for d in days]
    if any(other):
        series.append({"name": "Other", "color": OTHER, "values": other})
    return series


def pct_change(now: int, before: int) -> float | None:
    return None if before == 0 else round(100.0 * (now - before) / before)


def build(conn, days: int = 30, now: float | None = None) -> dict:
    now = now or time.time()
    dl = day_list(days, now)
    lo = start_of(dl[0])
    first_call = conn.execute("SELECT MIN(started_at) FROM calls").fetchone()[0] or now
    lo = max(lo, start_of(datetime.fromtimestamp(first_call).date().isoformat()))
    dl = [d for d in dl if start_of(d) >= lo]

    # calls per day by department (top 5 of all time keep their colour whatever the range)
    top = [r[0] for r in conn.execute("SELECT department FROM calls GROUP BY department ORDER BY COUNT(*) DESC LIMIT 5")]
    counts = {(r[0], r[1]): r[2] for r in conn.execute(
        f"SELECT {LOCAL_DAY}, department, COUNT(*) FROM calls WHERE started_at >= ? GROUP BY 1, 2", (lo,))}
    marks = defaultdict(list)
    for r in conn.execute("SELECT department, channel, mode, updated_at FROM channel_rules WHERE updated_at >= ?", (lo,)):
        d = datetime.fromtimestamp(r["updated_at"]).date().isoformat()
        marks[d].append(f'{r["channel"] or r["department"]}: {r["mode"]}')
    calls = {"days": dl, "series": stack(dl, counts, top),
             "marks": [{"day": d, "label": v[0] if len(v) == 1 else f"{len(v)} channel settings changed"}
                       for d, v in sorted(marks.items())]}

    # incidents per day by category
    icounts = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT date(first_call_at,'unixepoch','localtime'), category, COUNT(*) FROM incidents "
        "WHERE first_call_at >= ? GROUP BY 1, 2", (lo,))}
    incidents = {"days": dl, "series": stack(dl, icounts, CATEGORIES)}

    # when it's busy: average calls per hour, by weekday x hour (local)
    ndays = defaultdict(int)
    for d in dl:
        ndays[datetime.fromisoformat(d).weekday()] += 1
    grid = [[0.0] * 24 for _ in range(7)]
    for w, h, n in conn.execute("SELECT CAST(strftime('%w', started_at,'unixepoch','localtime') AS INT), "
                                "CAST(strftime('%H', started_at,'unixepoch','localtime') AS INT), COUNT(*) "
                                "FROM calls WHERE started_at >= ? GROUP BY 1, 2", (lo,)):
        wd = (w - 1) % 7                     # sqlite %w: 0 = Sunday -> Python weekday() 6
        grid[wd][h] = n / max(1, ndays[wd])
    heat = {"rows": WEEKDAYS, "values": [[round(v, 2) for v in row] for row in grid]}

    # transcription quality: share of transcribed (not log-only) calls with no speech
    q = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"SELECT {LOCAL_DAY}, COUNT(*), SUM(COALESCE(TRIM(transcript),'') = '') FROM calls "
        "WHERE started_at >= ? AND mode IS NULL AND transcribed_at IS NOT NULL AND transcribe_error IS NULL "
        "GROUP BY 1", (lo,))}
    quality = {"days": dl, "values": [round(100.0 * q[d][1] / q[d][0], 1) if d in q and q[d][0] else None for d in dl]}

    # KPI row: last 7 days vs the 7 before
    w0, w1 = now - 7 * 86400, now - 14 * 86400

    def two(sql: str) -> tuple[int, int]:
        a = conn.execute(sql, (w0, now)).fetchone()[0]
        b = conn.execute(sql, (w1, w0)).fetchone()[0]
        return a, b
    kpis = []
    for label, sql in [
        ("calls", "SELECT COUNT(*) FROM calls WHERE started_at >= ? AND started_at < ?"),
        ("incidents", "SELECT COUNT(*) FROM incidents WHERE first_call_at >= ? AND first_call_at < ?"),
        ("near home", "SELECT COUNT(*) FROM incidents WHERE near=1 AND first_call_at >= ? AND first_call_at < ?"),
        ("alerts", "SELECT COUNT(*) FROM alerts WHERE created_at >= ? AND created_at < ?"),
        ("pages (tones)", "SELECT COUNT(DISTINCT t.call_id) FROM call_tones t JOIN calls c ON c.id=t.call_id "
                          "WHERE c.started_at >= ? AND c.started_at < ?"),
    ]:
        a, b = two(sql)
        kpis.append({"label": label, "value": a, "before": b, "delta": pct_change(a, b),
                     "full_week_before": first_call <= w1})

    # busiest channels, this week vs last
    chans = [dict(r) for r in conn.execute(
        "SELECT department, channel, SUM(started_at >= ?) AS n, SUM(started_at < ?) AS prev, "
        "SUM(started_at >= ? AND COALESCE(TRIM(transcript),'')='' AND mode IS NULL) AS empty "
        "FROM calls WHERE started_at >= ? GROUP BY 1, 2 ORDER BY n DESC LIMIT 20", (w0, w0, w0, w1))]
    return {"range_days": days, "days": dl, "calls": calls, "incidents": incidents, "heat": heat,
            "quality": quality, "kpis": kpis, "channels": chans}
