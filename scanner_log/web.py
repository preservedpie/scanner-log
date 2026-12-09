"""Read-only web UI: Today (digest + incidents), incident timelines, conversations, all calls."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory
from markupsafe import Markup, escape

from . import channels as chan
from . import config, conversations, corrections, geo, realtime, retention, search, system, tones, trends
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
    """Mark search terms (word prefixes / phrases, as the search matched them)."""
    text = str(escape(text))
    terms = search.highlight_terms(q) if q else []
    if terms:
        alts = sorted((r"\s+".join(re.escape(str(escape(w))) for w in t.split()) for t in terms), key=len, reverse=True)
        text = re.sub(r"(?<!\w)(?:" + "|".join(alts) + r")[\w'-]*", lambda m: f"<mark>{m.group(0)}</mark>", text, flags=re.I)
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

RANGES = {"1": 1, "7": 7, "30": 30, "90": 90}


def call_filters(args, after_id: int | None = None, fts: bool = True) -> tuple[list[str], list]:
    where, params = [], []
    if q := args.get("q", "").strip():
        m = search.fts_query(q) if fts else None
        if m:
            where.append("c.id IN (SELECT rowid FROM calls_fts WHERE calls_fts MATCH ?)")
            params.append(m)
        else:
            like = f"%{q.strip(chr(34))}%"
            where.append("(c.transcript LIKE ? OR c.channel LIKE ? OR c.department LIKE ? OR c.freq_tgid LIKE ?)")
            params += [like] * 4
    for col in ("system", "department", "channel"):
        if v := args.get(col):
            where.append(f"c.{col} = ?")
            params.append(v)
    if d := args.get("date"):
        lo, hi = bounds(parse_day(d))
        where.append("c.started_at >= ? AND c.started_at < ?")
        params += [lo, hi]
    elif (r := args.get("range")) in RANGES:
        where.append("c.started_at >= ?")
        params.append(time.time() - RANGES[r] * 86400)
    if args.get("near"):
        where.append("c.id IN (SELECT ic.call_id FROM incident_calls ic JOIN incidents i ON i.id=ic.incident_id "
                     "WHERE i.near=1)")
    if args.get("paged"):
        where.append("c.id IN (SELECT call_id FROM call_tones)")
    if args.get("hidelog"):
        where.append("c.mode IS NULL")
    if after_id is not None:
        where.append("c.id > ?")
        params.append(after_id)
    if before := args.get("before", type=int):
        where.append("c.id < ?")
        params.append(before)
    return where, params


def query_calls(args, after_id: int | None = None):
    try:
        return _query_calls(args, after_id, fts=True)
    except sqlite3.OperationalError:   # odd FTS input: plain substring search instead
        return _query_calls(args, after_id, fts=False)


def count_calls(args) -> int | None:
    if not any(args.get(k) for k in ("q", "near", "paged", "range", "date", "system", "department", "channel")):
        return None
    for fts in (True, False):
        try:
            where, params = call_filters(args, fts=fts)
            return db().execute("SELECT COUNT(*) FROM calls c WHERE " + " AND ".join(where), params).fetchone()[0]
        except sqlite3.OperationalError:
            continue
    return None


def _query_calls(args, after_id: int | None, fts: bool):
    where, params = call_filters(args, after_id, fts)
    sql = ("SELECT c.*, i.id AS incident_id, i.title AS incident_title, i.near AS incident_near FROM calls c "
           "LEFT JOIN incident_calls ic ON ic.call_id = c.id LEFT JOIN incidents i ON i.id = ic.incident_id")
    sql += (" WHERE " + " AND ".join(where) if where else "") + " GROUP BY c.id ORDER BY c.id DESC LIMIT ?"
    params.append(PAGE)
    calls = [dict(r) for r in db().execute(sql, params)]
    if calls:
        names = tones.load_names(db())
        ids = [c["id"] for c in calls]
        found: dict[int, list[str]] = {}
        for r in db().execute(f"SELECT call_id, a, b FROM call_tones WHERE call_id IN ({','.join('?' * len(ids))})", ids):
            found.setdefault(r["call_id"], []).append(tones.name_for((r["a"], r["b"]), names) or tones.fmt_pair((r["a"], r["b"])))
        for c in calls:
            c["tones"] = found.get(c["id"], [])
    return calls


@app.route("/")
def index():
    calls = query_calls(request.args)
    opts = {c: [r[0] for r in db().execute(
        f"SELECT {c} FROM calls WHERE {c} != '' GROUP BY {c} ORDER BY COUNT(*) DESC LIMIT 200")]
        for c in ("system", "department", "channel")}
    return render_template("index.html", calls=calls, opts=opts, args=request.args, page=PAGE, nav="calls",
                           total=count_calls(request.args))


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
        alerts=[dict(r, call_id=realtime.call_id_of(r["external_id"])) for r in db().execute(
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
                           audio_days=retention.policy(db())["audio_days"],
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


# ------------------------------------------------------------------ channels: filter what's recorded / scanned

@app.route("/channels")
def channels_view():
    since = time.time() - 7 * 86400
    rows = [dict(r) for r in db().execute(
        "SELECT c.department, c.channel, COUNT(*) AS n7, MAX(c.started_at) AS last, "
        "SUM(COALESCE(TRIM(c.transcript),'')='' AND c.mode IS NULL) AS empty7, "
        "k.system_name, k.dept_index, k.chan_kind, k.chan_index "
        "FROM calls c LEFT JOIN channels k ON k.department=c.department AND k.channel=c.channel "
        "WHERE c.started_at >= ? GROUP BY c.department, c.channel", (since,))]
    seen = {(r["department"], r["channel"]) for r in rows}
    # channels heard before but not in the last 7 days (e.g. avoided ones) still need a row
    for r in db().execute("SELECT department, channel, system_name, dept_index, chan_kind, chan_index, last_seen "
                          "FROM channels"):
        if (r["department"], r["channel"]) not in seen:
            rows.append(dict(r, n7=0, empty7=0, last=r["last_seen"]))
    rules = chan.load_rules(db())
    applied = {(r["kind"], r["idx"]) for r in db().execute("SELECT kind, idx FROM scanner_avoids")}
    depts: dict[str, dict] = {}
    for r in rows:
        d = depts.setdefault(r["department"], {"name": r["department"], "systems": set(), "n7": 0, "last": 0,
                                               "channels": [], "rule": rules.get((r["department"], ""), "normal"),
                                               "dept_indexes": set()})
        d["n7"] += r["n7"]
        d["last"] = max(d["last"], r["last"] or 0)
        if r["system_name"]:
            d["systems"].add(r["system_name"])
        if r["dept_index"]:
            d["dept_indexes"].add(r["dept_index"])
        r["rule"] = rules.get((r["department"], r["channel"]))
        r["mode"] = chan.mode_for(rules, r["department"], r["channel"])
        r["on_scanner"] = bool(r["chan_index"] and (r["chan_kind"], r["chan_index"]) in applied) or \
            bool(r["dept_index"] and ("DEPT", r["dept_index"]) in applied)
        r["indexed"] = bool(r["dept_index"])
        d["channels"].append(r)
    for d in depts.values():
        d["channels"].sort(key=lambda r: -r["n7"])
        d["on_scanner"] = bool(d["dept_indexes"]) and all(("DEPT", i) in applied for i in d["dept_indexes"])
        d["indexed"] = bool(d["dept_indexes"])
    total = sum(d["n7"] for d in depts.values()) or 1
    return render_template("channels.html", nav="channels", depts=sorted(depts.values(), key=lambda d: -d["n7"]),
                           total=total, modes=chan.MODES, msg=request.args.get("msg"))


@app.post("/channels/rule")
def channels_rule():
    dept, ch, mode = request.form["department"], request.form.get("channel", ""), request.form["mode"]
    if mode not in chan.MODES:
        abort(400)
    chan.set_rule(db(), dept, ch, mode)
    what = f"{dept} › {ch}" if ch else dept
    note = {"avoid": "The scanner will skip it within 30 seconds (once it has been heard, so its index is known).",
            "log": "New calls are recorded but not transcribed or analyzed.",
            "normal": "Back to normal. If it was avoided, the scanner stops skipping it within 30 seconds."}[mode]
    return redirect(f"/channels?msg={what}: {mode}. {note}#d-{dept}")


# ------------------------------------------------------------------ paging tones

@app.route("/tones")
def tones_view():
    since = time.time() - 30 * 86400
    rows = [dict(r) for r in db().execute(
        "SELECT t.call_id, t.a, t.b, c.started_at, c.channel, c.department, c.transcript, c.audio_path, c.freq_tgid "
        "FROM call_tones t JOIN calls c ON c.id=t.call_id WHERE c.started_at >= ? ORDER BY c.started_at DESC", (since,))]
    names = {(r["a"], r["b"]): dict(r) for r in db().execute("SELECT * FROM tone_names")}
    groups = []
    for g in tones.group([(r["a"], r["b"]) for r in rows]):
        key = g[0]
        members = [r for r in rows if tones.same_pair((r["a"], r["b"]), key)]
        # speech in the paged call and the next call on the same channel within 60 s
        texts = []
        for r in members[:30]:
            texts.append(r["transcript"] or "")
            nxt = db().execute("SELECT transcript FROM calls WHERE freq_tgid=? AND id>? AND started_at<=? "
                               "ORDER BY id LIMIT 1", (r["freq_tgid"], r["call_id"], r["started_at"] + 60)).fetchone()
            if nxt:
                texts.append(nxt[0] or "")
        named = next((v for k, v in names.items() if tones.same_pair(k, key)), None)
        groups.append({
            "a": round(sum(p[0] for p in g) / len(g), 1), "b": round(sum(p[1] for p in g) / len(g), 1),
            "n": len(members), "n7": sum(1 for r in members if r["started_at"] >= time.time() - 7 * 86400),
            "last": members[0], "channels": sorted({r["channel"] for r in members}),
            "suggest": tones.suggest(texts), "named": named,
            "sample": next((r for r in members if r["transcript"]), members[0]),
        })
    groups.sort(key=lambda g: (g["named"] is None, -g["n"]))
    checked = db().execute("SELECT COUNT(*) FROM calls WHERE tones_checked=1 AND started_at>=?", (since,)).fetchone()[0]
    return render_template("tones.html", nav="tones", groups=groups, checked=checked, msg=request.args.get("msg"),
                           fmt=tones.fmt_pair)


@app.post("/tones/name")
def tones_name():
    a, b = float(request.form["a"]), float(request.form["b"])
    name = request.form.get("name", "").strip()[:60]
    near = 1 if request.form.get("near") else 0
    # replace any existing name for the same pair (measured frequencies wobble slightly)
    for r in db().execute("SELECT a, b FROM tone_names").fetchall():
        if tones.same_pair((r["a"], r["b"]), (a, b)):
            db().execute("DELETE FROM tone_names WHERE a=? AND b=?", (r["a"], r["b"]))
    if name:
        db().execute("INSERT INTO tone_names (a, b, name, near) VALUES (?,?,?,?)", (a, b, name, near))
    db().commit()
    label = tones.fmt_pair((a, b))
    return redirect(f"/tones?msg={label}: " + (f"named {name}" + (" (real-time alert when paged)" if near else "")
                                               if name else "name removed"))


# ------------------------------------------------------------------ incident map

MAP_RANGES = {"1": 1, "7": 7, "30": 30, "90": 90}


@app.route("/api/incidents")
def api_incidents():
    """Incidents in the last ?days= (default 7) with their map estimate (geo.py), newest first."""
    days = MAP_RANGES.get(request.args.get("days", "7"), 7)
    since = time.time() - days * 86400
    rows = [dict(r) for r in db().execute(
        "SELECT i.*, COUNT(ic.call_id) AS ncalls FROM incidents i JOIN incident_calls ic ON ic.incident_id=i.id "
        "WHERE i.first_call_at >= ? GROUP BY i.id ORDER BY i.first_call_at DESC", (since,))]
    out = []
    for r in rows:
        g = geo.describe(r) or {}
        out.append({"id": r["id"], "title": r["title"], "summary": r["summary"], "category": r["category"],
                    "interest": r["interest"], "near": bool(r["near"]), "first_call_at": r["first_call_at"],
                    "calls": r["ncalls"], "location": r["location"], "lat": r["geo_lat"], "lon": r["geo_lon"],
                    "kind": r["geo_kind"], "label": r["geo_label"], "distance": g.get("text"), "maps": g.get("maps")})
    return jsonify(out)


@app.route("/map")
def map_view():
    return render_template("map.html", nav="map", home=config.home_latlon(), ranges=MAP_RANGES,
                           days=request.args.get("days", "7"))


# ------------------------------------------------------------------ trends

TREND_RANGES = (14, 30, 90)


@app.route("/api/trends")
def api_trends():
    days = request.args.get("days", 30, type=int)
    return jsonify(trends.build(db(), days if days in TREND_RANGES else 30))


@app.route("/trends")
def trends_view():
    days = request.args.get("days", 30, type=int)
    days = days if days in TREND_RANGES else 30
    rules = chan.load_rules(db())
    t = trends.build(db(), days)
    for c in t["channels"]:
        c["mode"] = chan.mode_for(rules, c["department"], c["channel"])
    return render_template("trends.html", nav="trends", t=t, ranges=TREND_RANGES, days=days)


# ------------------------------------------------------------------ storage: retention + cleanup

def db_tables() -> list[tuple[str, int]]:
    try:
        rows = db().execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY 2 DESC LIMIT 10").fetchall()
        return [(r[0], r[1]) for r in rows]
    except sqlite3.OperationalError:      # dbstat not compiled in
        return []


def storage_page(candidate: dict | None = None, msg: str | None = None):
    saved = retention.policy(db())
    pol = candidate or saved
    nxt = retention.plan(db(), pol, data_dir=DATA_DIR).summary()
    runs = []
    for r in db().execute("SELECT * FROM cleanup_runs ORDER BY id DESC LIMIT 15"):
        r = dict(r)
        r["s"] = json.loads(r["summary"] or "{}")
        r["req"] = json.loads(r["request"] or "{}")
        runs.append(r)
    depts = [dict(r) for r in db().execute(
        "SELECT department, COUNT(*) AS n, SUM(audio_path IS NOT NULL) AS files, SUM(COALESCE(audio_bytes,0)) AS bytes "  # sizes fill in after the first cleanup
        "FROM calls GROUP BY department ORDER BY n DESC")]
    rules = chan.load_rules(db())
    for d in depts:
        d["mode"] = rules.get((d["department"], ""), "normal")
    pinned = {"calls": db().execute("SELECT COUNT(*) FROM calls WHERE keep=1").fetchone()[0],
              "incidents": db().execute("SELECT COUNT(*) FROM incidents WHERE keep=1").fetchone()[0]}
    return render_template("storage.html", nav="system", ov=retention.overview(db(), data_dir=DATA_DIR), next=nxt, pol=pol,
                           saved=saved, candidate=candidate is not None, fields=retention.FIELDS, runs=runs,
                           depts=depts, disk=system.storage(), tables=db_tables(), pinned=pinned,
                           pending=(DATA_DIR / retention.REQUEST).exists(), msg=msg or request.args.get("msg"),
                           classes=retention.CLASSES,
                           limits={c: retention.audio_limit(c, pol) for c in retention.CLASSES})


@app.route("/storage")
def storage_view():
    return storage_page()


@app.post("/storage/policy")
def storage_policy():
    try:
        values = {k: max(0, int(request.form.get(k, "") or 0)) for k in retention.FIELDS}
    except ValueError:
        return redirect("/storage?msg=Days must be whole numbers (0 = keep forever).")
    if request.form.get("action") == "preview":
        return storage_page(candidate=values, msg="Preview only: nothing saved. The numbers below are what the next "
                                                  "cleanup would delete with these settings.")
    retention.save_policy(db(), {k: str(v) for k, v in values.items()})
    s = retention.plan(db(), data_dir=DATA_DIR).summary()
    return redirect(f"/storage?msg=Saved. The next cleanup (hourly, or 'run cleanup now') will delete audio of "
                    f"{sum(x['n'] for x in s['audio'].values())} calls and {s['calls_deleted']} call rows.")


@app.post("/storage/run")
def storage_run():
    action = request.form.get("action", "run")
    if action == "purge":
        dept, scope = request.form.get("department", ""), request.form.get("scope", "audio")
        if not dept or scope not in ("audio", "all") or request.form.get("confirm") != "yes":
            return redirect("/storage?msg=Purge not started: pick a department and tick the confirmation box.#purge")
        retention.request(DATA_DIR, action="purge", department=dept, scope=scope)
        what = f"Purge of {dept} ({'audio only' if scope == 'audio' else 'calls and audio'})"
    elif action == "vacuum":
        retention.request(DATA_DIR, action="vacuum")
        what = "Cleanup + database compaction"
    else:
        retention.request(DATA_DIR, action="run")
        what = "Cleanup"
    return redirect(f"/storage?msg={what} requested: the recorder picks it up within a few seconds. Reload to see the result.")


@app.post("/pin/<kind>/<int:oid>")
def pin(kind, oid):
    table = {"call": "calls", "incident": "incidents"}.get(kind) or abort(404)
    db().execute(f"UPDATE {table} SET keep = CASE WHEN COALESCE(keep,0)=1 THEN 0 ELSE 1 END WHERE id=?", (oid,))
    db().commit()
    back = request.referrer or "/"
    return redirect(back if back.startswith(request.host_url) or back.startswith("/") else "/")


# ------------------------------------------------------------------ transcript corrections

_suggest_cache: dict = {"at": 0.0, "items": []}


def correction_suggestions() -> list[tuple[str, str, int]]:
    if time.time() - _suggest_cache["at"] < 600:
        return _suggest_cache["items"]
    from . import places
    names = [p.name for p in places.load_places()] + [config.HOME_NAME]
    names += [r[0] for r in db().execute("SELECT DISTINCT department FROM calls UNION SELECT DISTINCT channel FROM calls")]
    names += [r[0] for r in db().execute("SELECT name FROM tone_names")]
    texts = [r[0] for r in db().execute("SELECT transcript FROM calls WHERE started_at>=? AND transcript != ''",
                                        (time.time() - 30 * 86400,))]
    existing = {r[0].lower() for r in db().execute("SELECT wrong FROM corrections")}
    items = corrections.suggest(texts, corrections.vocabulary(names), existing)
    _suggest_cache.update(at=time.time(), items=items)
    return items


@app.route("/corrections")
def corrections_view():
    call = None
    if cid := request.args.get("call", type=int):
        r = db().execute("SELECT id, started_at, channel, transcript, transcript_raw, audio_path FROM calls WHERE id=?",
                         (cid,)).fetchone()
        call = dict(r) if r else None
    rules = [dict(r) for r in db().execute("SELECT * FROM corrections ORDER BY created_at DESC")]
    n = corrections.counts(db())
    for r in rules:
        r["calls"] = n.get(r["wrong"], 0)
    return render_template("corrections.html", nav="corrections", rules=rules, call=call,
                           suggestions=correction_suggestions(), msg=request.args.get("msg"))


@app.post("/corrections/add")
def corrections_add():
    wrong, right = request.form.get("wrong", ""), request.form.get("right", "")
    try:
        changed = corrections.add(db(), wrong, right)
    except ValueError as e:
        return redirect(f"/corrections?msg=Not saved: {e}.")
    _suggest_cache["at"] = 0.0
    back = request.form.get("call")
    return redirect(f"/corrections?msg=“{' '.join(wrong.split())}” → “{right.strip()}”: {changed} transcript(s) updated."
                    + (f"&call={back}" if back else ""))


@app.post("/corrections/delete")
def corrections_delete():
    wrong = request.form["wrong"]
    restored = corrections.remove(db(), wrong)
    _suggest_cache["at"] = 0.0
    return redirect(f"/corrections?msg=Removed “{wrong}”: {restored} transcript(s) back to what Whisper heard.")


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
