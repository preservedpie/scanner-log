"""Read-only web UI: Today (digest + incidents), incident timelines, conversations, all calls."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory
from markupsafe import Markup, escape

from . import config, conversations, geo, system
from .db import connect

DATA_DIR = Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log"))
PAGE = 100

app = Flask(__name__)


@app.context_processor
def site():
    return {"site_name": config.SITE_NAME, "home_name": config.HOME_NAME}
_conn = None


def db():
    global _conn
    if _conn is None:
        _conn = connect(DATA_DIR / "calls.db")
    return _conn


# ------------------------------------------------------------------ template filters

@app.template_filter("ts")
def fmt_ts(t):
    return datetime.fromtimestamp(t).strftime("%a %b %d %H:%M:%S")


@app.template_filter("hm")
def fmt_hm(t):
    return datetime.fromtimestamp(t).strftime("%-I:%M %p") if t else ""


@app.template_filter("hms")
def fmt_hms(t):
    return datetime.fromtimestamp(t).strftime("%-I:%M:%S")


@app.template_filter("hl")
def highlight(text, q):
    text = str(escape(text))
    if q:
        text = re.sub(re.escape(str(escape(q))), lambda m: f"<mark>{m.group(0)}</mark>", text, flags=re.I)
    return Markup(text)


def parse_day(s: str | None) -> datetime:
    try:
        return datetime.strptime(s, "%Y-%m-%d") if s else datetime.now()
    except ValueError:
        abort(400)


def bounds(day: datetime) -> tuple[float, float]:
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


# ------------------------------------------------------------------ all calls

def query_calls(args, after_id: int | None = None):
    where, params = [], []
    if q := args.get("q", "").strip():
        where.append("(c.transcript LIKE ? OR c.channel LIKE ? OR c.department LIKE ? OR c.freq_tgid LIKE ?)")
        params += [f"%{q}%"] * 4
    for col in ("system", "department", "channel"):
        if v := args.get(col):
            where.append(f"c.{col} = ?")
            params.append(v)
    if d := args.get("date"):
        lo, hi = bounds(parse_day(d))
        where.append("c.started_at >= ? AND c.started_at < ?")
        params += [lo, hi]
    if after_id is not None:
        where.append("c.id > ?")
        params.append(after_id)
    if before := args.get("before", type=int):
        where.append("c.id < ?")
        params.append(before)
    sql = ("SELECT c.*, i.id AS incident_id, i.title AS incident_title, i.near AS incident_near FROM calls c "
           "LEFT JOIN incident_calls ic ON ic.call_id = c.id LEFT JOIN incidents i ON i.id = ic.incident_id")
    sql += (" WHERE " + " AND ".join(where) if where else "") + " GROUP BY c.id ORDER BY c.id DESC LIMIT ?"
    params.append(PAGE)
    return [dict(r) for r in db().execute(sql, params)]


@app.route("/")
def index():
    calls = query_calls(request.args)
    opts = {c: [r[0] for r in db().execute(
        f"SELECT {c} FROM calls WHERE {c} != '' GROUP BY {c} ORDER BY COUNT(*) DESC LIMIT 200")]
        for c in ("system", "department", "channel")}
    return render_template("index.html", calls=calls, opts=opts, args=request.args, page=PAGE, nav="calls")


# ------------------------------------------------------------------ today / incidents

def incident_rows(lo: float, hi: float) -> list[dict]:
    rows = [dict(r) for r in db().execute(
        "SELECT i.*, COUNT(ic.call_id) AS ncalls FROM incidents i JOIN incident_calls ic ON ic.incident_id=i.id "
        "WHERE i.first_call_at >= ? AND i.first_call_at < ? GROUP BY i.id "
        "ORDER BY i.interest DESC, i.first_call_at DESC", (lo, hi))]
    for r in rows:
        r["hits"] = json.loads(r["near_hits"] or "[]")
        r["geo"] = geo.describe(r)
        r["channels"] = [x[0] for x in db().execute(
            "SELECT c.channel FROM calls c JOIN incident_calls ic ON ic.call_id=c.id WHERE ic.incident_id=? "
            "GROUP BY c.channel ORDER BY COUNT(*) DESC LIMIT 3", (r["id"],))]
    return rows


@app.route("/today")
def today():
    day = parse_day(request.args.get("date"))
    lo, hi = bounds(day)
    incs = incident_rows(lo, hi)
    digest = db().execute("SELECT * FROM digests WHERE day=?", (day.strftime("%Y-%m-%d"),)).fetchone()
    stats = json.loads(digest["stats"]) if digest and digest["stats"] else {}
    stats.setdefault("calls", db().execute("SELECT COUNT(*) FROM calls WHERE started_at>=? AND started_at<?",
                                           (lo, hi)).fetchone()[0])
    stats["incidents"] = len(incs)
    stats["near"] = sum(1 for i in incs if i["near"])
    is_today = day.date() == datetime.now().date()
    return render_template(
        "today.html", nav="today", day_label=day.strftime("%A, %B %-d"),
        prev=(day - timedelta(days=1)).strftime("%Y-%m-%d"),
        next=None if is_today else (day + timedelta(days=1)).strftime("%Y-%m-%d"),
        digest=digest, stats=stats,
        near=[i for i in incs if i["near"]],
        notable=[i for i in incs if not i["near"] and i["interest"] >= 3],
        routine=[i for i in incs if not i["near"] and i["interest"] < 3],
        alerts=[dict(r) for r in db().execute(
            "SELECT * FROM alerts WHERE created_at>=? AND created_at<? ORDER BY created_at DESC", (lo, hi))],
        weather=[dict(r) for r in db().execute(
            "SELECT * FROM external_events WHERE source='nws' AND COALESCE(ends_at, 1e12) >= ? "
            "AND COALESCE(starts_at, 0) < ? ORDER BY starts_at", (time.time() if is_today else lo, hi))],
        last_run=db().execute("SELECT * FROM analyzer_runs ORDER BY id DESC LIMIT 1").fetchone(),
        model=os.environ.get("LLM_MODEL", "qwen3.5:9b"),
    )


@app.route("/incident/<int:iid>")
def incident(iid):
    inc = db().execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone()
    if inc is None:
        abort(404)
    calls = [dict(r) for r in db().execute(
        "SELECT c.* FROM calls c JOIN incident_calls ic ON ic.call_id=c.id WHERE ic.incident_id=? "
        "ORDER BY c.started_at", (iid,))]
    return render_template("incident.html", nav="today", inc=dict(inc), calls=calls, geo=geo.describe(dict(inc)),
                           hits=json.loads(inc["near_hits"] or "[]"),
                           day=datetime.fromtimestamp(inc["first_call_at"]).strftime("%Y-%m-%d"))


# ------------------------------------------------------------------ conversations

@app.route("/conversations")
def conversations_view():
    day = parse_day(request.args.get("date"))
    lo, hi = bounds(day)
    calls = [dict(r) for r in db().execute(
        "SELECT c.*, ic.incident_id FROM calls c LEFT JOIN incident_calls ic ON ic.call_id=c.id "
        "WHERE c.started_at>=? AND c.started_at<? GROUP BY c.id ORDER BY c.started_at", (lo, hi))]
    channels = sorted({c["channel"] for c in calls if c["channel"]})
    if ch := request.args.get("channel"):
        calls = [c for c in calls if c["channel"] == ch]
    incs = {r["id"]: dict(r) for r in db().execute(
        "SELECT id, title, near FROM incidents WHERE last_call_at>=? AND first_call_at<?", (lo, hi))}
    q = request.args.get("q", "").strip().lower()
    out = []
    for conv in conversations.group(calls):
        if len(conv) < 2 and not request.args.get("all"):
            continue
        if q and not any(q in (c["transcript"] or "").lower() for c in conv):
            continue
        ids = list(dict.fromkeys(c["incident_id"] for c in conv if c["incident_id"] in incs))
        out.append({"channel": conv[0]["channel"], "department": conv[0]["department"], "calls": conv,
                    "start": conv[0]["started_at"], "end": conv[-1]["started_at"] + conv[-1]["duration"],
                    "seconds": sum(c["duration"] for c in conv), "incidents": [incs[i] for i in ids]})
    out.reverse()
    return render_template("conversations.html", nav="conv", convs=out, channels=channels,
                           day=day.strftime("%Y-%m-%d"), args=request.args)


# ------------------------------------------------------------------ system / jobs

@app.template_filter("ago")
def fmt_ago(t):
    if not t:
        return "never"
    d = time.time() - float(t)
    future = d < 0
    d = abs(d)
    s = (f"{d:.0f}s" if d < 90 else f"{d / 60:.0f} min" if d < 5400 else
         f"{d / 3600:.1f} h" if d < 172800 else f"{d / 86400:.0f} d")
    return f"in {s}" if future else f"{s} ago"


@app.template_filter("dur")
def fmt_dur(sec):
    if sec is None:
        return "–"
    sec = float(sec)
    return f"{sec:.0f}s" if sec < 90 else f"{sec / 60:.1f} min"


@app.template_filter("size")
def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


@app.route("/system")
def system_view():
    return render_template("system.html", nav="system", s=system.collect(db()), msg=request.args.get("msg"),
                           push=bool(os.environ.get("HA_TOKEN")),
                           first_call=db().execute("SELECT MIN(started_at) FROM calls WHERE audio_path IS NOT NULL").fetchone()[0])


@app.route("/api/system")
def api_system():
    return jsonify(system.collect(db()))


@app.route("/api/system/job")
def api_system_job():
    """Light poll for the System page while a run is in progress."""
    s = {r["key"]: r["value"] for r in db().execute("SELECT key, value FROM status WHERE key='analyze_progress'")}
    prog = json.loads(s.get("analyze_progress") or "{}")
    u = system.units()
    return jsonify({"state": system.job_state(prog, u.get("scanner-log-analyze.service") if u else None, time.time()),
                    "progress": prog, "now": time.time()})


@app.post("/system/analyze")
def system_analyze():
    mode = request.form.get("mode", "full")
    system.request_analyze(mode)
    what = "Digest rebuild" if mode == "digest" else "Analyzer run"
    return redirect(f"/system?msg={what} requested. It starts within a few seconds, or right after the current run.")


@app.post("/system/retry-transcripts")
def system_retry():
    n = system.retry_failed_transcripts(db())
    return redirect(f"/system?msg={n} failed transcription(s) queued for retry. Whisper picks them up within a minute.")


# ------------------------------------------------------------------ API + audio

@app.route("/api/calls")
def api_calls():
    return jsonify(query_calls(request.args, request.args.get("after", type=int)))


@app.route("/api/status")
def api_status():
    st = {r["key"]: r["value"] for r in db().execute("SELECT key, value FROM status")}
    st["recorder_alive"] = time.time() - float(st.get("heartbeat", 0)) < 15
    st["calls_today"] = db().execute("SELECT COUNT(*) FROM calls WHERE started_at >= ?",
                                     (bounds(datetime.now())[0],)).fetchone()[0]
    st["pending_transcripts"] = db().execute("SELECT COUNT(*) FROM calls WHERE transcribed_at IS NULL").fetchone()[0]
    run = db().execute("SELECT * FROM analyzer_runs ORDER BY id DESC LIMIT 1").fetchone()
    st["last_analyzer_run"] = dict(run) if run else None
    return jsonify(st)


@app.route("/api/today")
def api_today():
    """Compact JSON of the Today page, for small displays (e-paper etc.)."""
    day = parse_day(request.args.get("date"))
    lo, hi = bounds(day)
    incs = incident_rows(lo, hi)
    digest = db().execute("SELECT * FROM digests WHERE day=?", (day.strftime("%Y-%m-%d"),)).fetchone()

    def inc(i):
        g = i.get("geo") or {}
        return {"id": i["id"], "title": i["title"], "summary": i["summary"], "category": i["category"],
                "interest": i["interest"], "near": bool(i["near"]), "first_call_at": i["first_call_at"],
                "last_call_at": i["last_call_at"], "calls": i["ncalls"], "channels": i["channels"],
                "distance": g.get("text")}

    recent = [dict(r) for r in db().execute(
        "SELECT c.started_at, c.channel, c.transcript, i.title AS incident_title FROM calls c "
        "LEFT JOIN incident_calls ic ON ic.call_id=c.id LEFT JOIN incidents i ON i.id=ic.incident_id "
        "WHERE c.started_at>=? AND c.started_at<? AND COALESCE(TRIM(c.transcript), '') != '' "
        "GROUP BY c.id ORDER BY c.started_at DESC LIMIT ?",
        (lo, hi, min(request.args.get("recent", 10, type=int), 50)))]
    heartbeat = db().execute("SELECT value FROM status WHERE key='heartbeat'").fetchone()
    run = db().execute("SELECT finished_at FROM analyzer_runs ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify({
        "day": day.strftime("%Y-%m-%d"),
        "calls": db().execute("SELECT COUNT(*) FROM calls WHERE started_at>=? AND started_at<?",
                              (lo, hi)).fetchone()[0],
        "digest": digest["text"] if digest else None,
        "digest_updated_at": digest["updated_at"] if digest else None,
        "near": [inc(i) for i in incs if i["near"]],
        "notable": [inc(i) for i in incs if not i["near"] and (i["interest"] or 0) >= 3],
        "routine_count": sum(1 for i in incs if not i["near"] and (i["interest"] or 0) < 3),
        "recent": recent,
        "recorder_alive": bool(heartbeat) and time.time() - float(heartbeat[0]) < 15,
        "last_analyzer_run_at": run["finished_at"] if run else None,
    })


@app.route("/audio/<path:rel>")
def audio(rel):
    if not rel.endswith(".mp3"):
        abort(404)
    return send_from_directory(DATA_DIR / "audio", rel)


def main():
    from waitress import serve
    serve(app, host=os.environ.get("WEB_HOST", "0.0.0.0"), port=int(os.environ.get("WEB_PORT", "8080")))


if __name__ == "__main__":
    main()
