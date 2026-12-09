"""Hourly analyzer: turn new calls into incidents, decide what's near home, alert, and write
the "today so far" digest.

Division of labour (on purpose):
  * code decides facts: which calls, times, channels, nearness (places.py), alert thresholds, counts
  * the LLM only groups calls into incidents, rates interest, and writes the prose
Run by scanner-log-analyze.timer, or on demand from the web UI (System page): the web app drops
DATA_DIR/analyze.request and scanner-log-analyze.path starts the same service. Safe to run by hand:
`scanner-log-analyze [--digest-only]`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import config, geo, llm, places
from .db import connect
from .notify import notify

log = logging.getLogger("scanner-log-analyze")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log"))
CHUNK = int(os.environ.get("ANALYZE_CHUNK", "80"))
MAX_BACKLOG_H = float(os.environ.get("ANALYZE_MAX_BACKLOG_HOURS", "6"))
OPEN_HOURS = float(os.environ.get("INCIDENT_OPEN_HOURS", "3"))
ALERT_NEAR_MIN = int(os.environ.get("ALERT_NEAR_MIN_INTEREST", "3"))
ALERT_ANYWHERE_MIN = int(os.environ.get("ALERT_ANYWHERE_MIN_INTEREST", "5"))
NWS_POINT = os.environ.get("NWS_POINT") or ("%.4f,%.4f" % config.home_latlon() if config.home_latlon() else "")
MIN_WORDS = 3
REQUEST_FILE = DATA_DIR / "analyze.request"
LOG_FILE = DATA_DIR / "analyze.log"

CATEGORIES = ["fire", "ems", "crash", "crime", "traffic", "animal", "hazard", "weather", "community", "other"]

SYSTEM = f"""You analyze transcribed police/fire/EMS radio traffic from {config.AREA}.
Transcripts come from speech-to-text and contain errors; unit numbers and 10-codes are common.

Group the NEW calls into incidents. One real-world event often spans several calls and channels
(dispatch, then units responding, arriving, clearing). A call can belong to at most one incident.
If new calls continue one of the OPEN incidents listed, set existing_id to that incident's id and
write the title/summary/location for the whole incident so far. Otherwise existing_id = 0.
Skip radio checks, unit status with no event, and unintelligible fragments: not every call needs an incident.

Rules:
- Only state what the transcripts explicitly say. NEVER add a weapon, type of crime, injury, cause, town or
  address that was not spoken. If it's unclear what happened, use neutral words ("police call at an apartment
  complex", "possible threat") and say it's unclear. A wrong scary title is worse than a vague one.
- Do not put people's names, dates of birth, phone numbers or license plates in titles or summaries.
- location: address / cross streets / business / town exactly as spoken, or "". Don't guess a town.
- status: "cleared" if units cleared or it was cancelled, otherwise "active".
- category: fire (fires, smoke, fire alarms), ems (medical, overdose, injuries), crash (vehicle crashes),
  crime (police: thefts, disturbances, threats, suspects), traffic (traffic stops, road hazards, closures),
  animal, hazard (wires down, gas leaks, spills, trees), weather, community (events, public notices), other.
- interest 1-5, judged on what the transcripts CONFIRM, using the latest information (a reported fire that
  turns out to be a false alarm or an overheated appliance is 2, not 5):
  5 = major: structure fire, serious crash with injuries, shooting/standoff, missing child, evacuation, major road closure
  4 = notable: vehicle fire, water/ice rescue, large police presence, hazmat, crash blocking a highway
  3 = interesting or unusual: animal rescues (kitten in a storm drain), loose livestock, odd situations, wildlife, community events
  2 = routine: traffic stops, alarms, medical calls, welfare checks, minor crashes, thefts
  1 = trivial
"""

SCHEMA = {
    "type": "object",
    "properties": {"incidents": {"type": "array", "items": {"type": "object", "properties": {
        "existing_id": {"type": "integer"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "category": {"type": "string", "enum": CATEGORIES},
        "location": {"type": "string"},
        "call_ids": {"type": "array", "items": {"type": "integer"}},
        "interest": {"type": "integer", "minimum": 1, "maximum": 5},
        "status": {"type": "string", "enum": ["active", "cleared"]}},
        "required": ["existing_id", "title", "summary", "category", "location", "call_ids", "interest", "status"]}}},
    "required": ["incidents"],
}

DIGEST_SYSTEM = f"""You write a short daily briefing for someone who lives in {config.HOME_NAME}, about
what local police/fire/EMS radio traffic shows happened today. Plain, friendly, factual; no drama.
Use only the facts given. Structure:
1. One or two sentences on the most notable thing that happened (the biggest incident, or what was near
   {config.HOME_NAME}). Do NOT call the day busy, quiet, active or eventful and do not quote call or incident
   counts, unless a "Volume:" line is given; then say that, in your own words, once.
2. "Near you:" bullet list of incidents marked NEAR (or "Nothing near {config.HOME_NAME} so far." if none).
3. "Around the county:" bullets for the most notable other incidents (interest 3+), at most 8.
4. Only if a "Weather alerts:" line is given, one line about them. Otherwise say nothing about weather.
Keep it under 250 words. Times are local, 24h -> write them like 3:40 PM.
Copy addresses, places and numbers exactly as given; never add details that are not in the facts."""


def hhmm(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M")


def get_status(conn, key: str, default=None):
    r = conn.execute("SELECT value FROM status WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_status(conn, key: str, value) -> None:
    conn.execute("INSERT INTO status(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value, updated_at=excluded.updated_at", (key, str(value), time.time()))


# ---------------------------------------------------------------- pure helpers (unit tested)

def validate(raw: list[dict], chunk_ids: set[int], open_ids: set[int]) -> list[dict]:
    """Clean up LLM output: keep only call ids from this chunk, one incident per call,
    reject degenerate 'everything is one incident' answers, unknown existing ids -> new."""
    out, used = [], set()
    for inc in raw:
        ids = [i for i in dict.fromkeys(inc.get("call_ids", [])) if i in chunk_ids and i not in used]
        if not ids:
            continue
        if len(chunk_ids) >= 20 and len(ids) > 0.6 * len(chunk_ids):
            log.warning("dropping degenerate incident covering %d/%d calls: %s", len(ids), len(chunk_ids),
                        inc.get("title"))
            continue
        used.update(ids)
        inc = dict(inc, call_ids=ids)
        if inc.get("existing_id") not in open_ids:
            inc["existing_id"] = 0
        inc["interest"] = min(5, max(1, int(inc.get("interest", 2))))
        if inc.get("category") not in CATEGORIES:
            inc["category"] = "other"
        out.append(inc)
    return out


MAJOR_WORDS = re.compile(
    r"\b(fire|flames|smoke|shots?|shooting|gun|stab\w*|crash|rollover|entrap\w*|trapped|injur\w*|unresponsive|"
    r"evacuat\w*|missing|amber alert|standoff|swat|hazmat|drown\w*|explosion|collapse)\b", re.I)


def major_evidence(texts: list[str], ncalls: int) -> bool:
    """A county-wide 'big event' alert needs more than the LLM's say-so: several calls and
    at least one big-event word actually spoken on the radio."""
    return ncalls >= 3 and any(MAJOR_WORDS.search(t or "") for t in texts)


def should_alert(near: bool, interest: int, alerted: int | None, evidence: bool = True) -> bool:
    """Alert when something near home reaches ALERT_NEAR_MIN, or anything reaches ALERT_ANYWHERE_MIN
    with spoken evidence. Re-alert only if interest rises above what we already alerted at."""
    threshold_hit = (near and interest >= ALERT_NEAR_MIN) or (interest >= ALERT_ANYWHERE_MIN and evidence)
    return threshold_hit and (alerted is None or interest > alerted)


def attach_short_neighbours(incident_ids: list[int], calls_by_id: dict[int, dict], all_calls: list[dict],
                            window: float = 30.0) -> list[int]:
    """Short calls ("copy", "10-4") were not shown to the LLM; attach those that sit right next to an
    incident's call on the same talkgroup so the incident timeline reads naturally."""
    ids = set(incident_ids)
    for c in all_calls:
        if c["id"] in ids or len((c["transcript"] or "").split()) >= MIN_WORDS:
            continue
        for i in incident_ids:
            o = calls_by_id[i]
            if o["freq_tgid"] == c["freq_tgid"] and abs(c["started_at"] - o["started_at"]) <= window:
                ids.add(c["id"])
                break
    return sorted(ids, key=lambda i: calls_by_id[i]["started_at"])


# ---------------------------------------------------------------- analysis

def fmt_call(c: dict) -> str:
    return f'[{c["id"]}] {hhmm(c["started_at"])} {c["department"]} / {c["channel"]}: {c["transcript"]}'


def open_incidents(conn, now: float) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM incidents WHERE status='open' AND last_call_at >= ? ORDER BY last_call_at",
        (now - OPEN_HOURS * 3600,))]


def upsert_incident(conn, inc: dict, calls_by_id: dict[int, dict], now: float) -> tuple[int, bool]:
    first = min(calls_by_id[i]["started_at"] for i in inc["call_ids"])
    last = max(calls_by_id[i]["started_at"] + calls_by_id[i]["duration"] for i in inc["call_ids"])
    status = "closed" if inc["status"] == "cleared" else "open"
    if inc["existing_id"]:
        iid = inc["existing_id"]
        conn.execute("UPDATE incidents SET updated_at=?, last_call_at=MAX(last_call_at, ?), "
                     "first_call_at=MIN(first_call_at, ?), title=?, summary=?, category=?, location=?, "
                     "interest=?, status=? WHERE id=?",
                     (now, last, first, inc["title"], inc["summary"], inc["category"], inc["location"],
                      inc["interest"], status, iid))
        new = False
    else:
        iid = conn.execute(
            "INSERT INTO incidents (created_at, updated_at, first_call_at, last_call_at, title, summary, "
            "category, location, interest, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now, now, first, last, inc["title"], inc["summary"], inc["category"], inc["location"],
             inc["interest"], status)).lastrowid
        new = True
    conn.executemany("INSERT OR IGNORE INTO incident_calls (incident_id, call_id) VALUES (?,?)",
                     [(iid, cid) for cid in inc["call_ids"]])
    return iid, new


def refresh_near(conn, iid: int) -> dict:
    inc = dict(conn.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone())
    texts = [r[0] or "" for r in conn.execute(
        "SELECT c.transcript FROM calls c JOIN incident_calls ic ON ic.call_id=c.id WHERE ic.incident_id=?", (iid,))]
    m = places.match(" . ".join(texts + [inc["location"] or "", inc["title"] or ""]))
    conn.execute("UPDATE incidents SET near=?, near_hits=? WHERE id=?",
                 (int(m.near), json.dumps(sorted(set(m.hits))), iid))
    inc.update(near=int(m.near), near_hits=json.dumps(sorted(set(m.hits))))
    return inc


def channels_for(conn, iid: int) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT c.channel FROM calls c JOIN incident_calls ic ON ic.call_id=c.id WHERE ic.incident_id=? "
        "GROUP BY c.channel ORDER BY COUNT(*) DESC", (iid,))]


def maybe_alert(conn, inc: dict) -> None:
    texts = [r[0] for r in conn.execute(
        "SELECT c.transcript FROM calls c JOIN incident_calls ic ON ic.call_id=c.id WHERE ic.incident_id=?", (inc["id"],))]
    if not should_alert(bool(inc["near"]), inc["interest"], inc["alerted_interest"], major_evidence(texts, len(texts))):
        return
    where = inc["location"] or "location unclear"
    d = geo.describe(inc)
    if d and "mi" in d:
        where += f' ({d["text"]} from home, {inc["geo_kind"]}-level guess)'
    near = "Near you: " if inc["near"] else ""
    title = f'{near}{inc["title"]}'
    chans = ", ".join(channels_for(conn, inc["id"])[:3])
    msg = f'{where} · {hhmm(inc["first_call_at"])}–{hhmm(inc["last_call_at"])} · {chans}\n{inc["summary"]}'
    delivered = notify(title, msg, f'/incident/{inc["id"]}')
    conn.execute("INSERT INTO alerts (created_at, incident_id, title, message, delivered) VALUES (?,?,?,?,?)",
                 (time.time(), inc["id"], title, msg, delivered))
    conn.execute("UPDATE incidents SET alerted_interest=? WHERE id=?", (inc["interest"], inc["id"]))
    log.info("ALERT (%s) %s | %s", delivered or "ui-only", title, msg.splitlines()[0])


def analyze_calls(conn, now: float) -> dict:
    last_id = int(get_status(conn, "analyze_last_call_id", 0))
    if last_id == 0:  # first run: don't chew through the whole history
        r = conn.execute("SELECT COALESCE(MAX(id),0) FROM calls WHERE started_at < ?", (now - 2 * 3600,)).fetchone()
        last_id = r[0]
    # Stop before the first call still waiting for whisper so it isn't skipped.
    pending = conn.execute("SELECT MIN(id) FROM calls WHERE id > ? AND transcribed_at IS NULL", (last_id,)).fetchone()[0]
    upper = (pending - 1) if pending else 1 << 62
    rows = [dict(r) for r in conn.execute(
        "SELECT id, started_at, duration, freq_tgid, department, channel, transcript FROM calls "
        "WHERE id > ? AND id <= ? AND started_at >= ? ORDER BY id", (last_id, upper, now - MAX_BACKLOG_H * 3600))]
    stats = {"from": last_id, "to": last_id, "calls": len(rows), "new": 0, "updated": 0, "llm_s": 0.0}
    if not rows:
        return stats
    calls_by_id = {c["id"]: c for c in rows}
    substantive = [c for c in rows if len((c["transcript"] or "").split()) >= MIN_WORDS]
    touched: set[int] = set()
    nchunks = -(-len(substantive) // CHUNK)
    for n, i in enumerate(range(0, len(substantive), CHUNK), 1):
        chunk = substantive[i:i + CHUNK]
        progress(conn, f"LLM chunk {n}/{nchunks} ({len(chunk)} calls)", chunk=n, chunks=nchunks,
                 calls=len(rows), substantive=len(substantive))
        opens = open_incidents(conn, now)
        ctx = "\n".join(f'#{o["id"]} [{hhmm(o["first_call_at"])}-{hhmm(o["last_call_at"])}] {o["title"]} '
                        f'@ {o["location"] or "?"}: {o["summary"]}' for o in opens) or "(none)"
        prompt = f"OPEN incidents:\n{ctx}\n\nNEW calls:\n" + "\n".join(fmt_call(c) for c in chunk)
        content, secs = llm.chat(SYSTEM, prompt, SCHEMA)
        stats["llm_s"] += secs
        incs = validate(json.loads(content).get("incidents", []), {c["id"] for c in chunk}, {o["id"] for o in opens})
        log.info("chunk %d calls -> %d incidents in %.0fs", len(chunk), len(incs), secs)
        for inc in incs:
            inc["call_ids"] = attach_short_neighbours(inc["call_ids"], calls_by_id, rows)
            iid, new = upsert_incident(conn, inc, calls_by_id, now)
            stats["new" if new else "updated"] += 1
            touched.add(iid)
        conn.commit()
    progress(conn, "alerts, nearness and map estimates")
    for iid in touched:
        inc = geo.locate_incident(conn, refresh_near(conn, iid))
        conn.commit()
        maybe_alert(conn, inc)
    conn.execute("UPDATE incidents SET status='closed' WHERE status='open' AND last_call_at < ?",
                 (now - OPEN_HOURS * 3600,))
    stats["to"] = rows[-1]["id"]
    set_status(conn, "analyze_last_call_id", stats["to"])
    conn.commit()
    return stats


# ---------------------------------------------------------------- third-party: NWS weather alerts

def fetch_nws(conn) -> None:
    if not NWS_POINT:  # no HOME_LATLON / NWS_POINT configured
        return
    try:
        req = urllib.request.Request(f"https://api.weather.gov/alerts/active?point={NWS_POINT}",
                                     headers={"User-Agent": "scanner-log/0.4", "Accept": "application/geo+json"})
        feats = json.load(urllib.request.urlopen(req, timeout=30))["features"]
    except Exception as e:  # weather is a nice-to-have; never fail the run over it
        log.warning("NWS fetch failed: %s", e)
        return
    ts = lambda s: datetime.fromisoformat(s).timestamp() if s else None  # noqa: E731
    for f in feats:
        p = f["properties"]
        eid = "nws:" + p["id"]
        is_new = conn.execute("SELECT 1 FROM external_events WHERE id=?", (eid,)).fetchone() is None
        conn.execute("INSERT INTO external_events (id, source, fetched_at, starts_at, ends_at, severity, headline, "
                     "description, url) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                     "fetched_at=excluded.fetched_at, ends_at=excluded.ends_at, headline=excluded.headline",
                     (eid, "nws", time.time(), ts(p.get("onset") or p.get("effective")),
                      ts(p.get("ends") or p.get("expires")), p.get("severity"), p.get("headline"),
                      (p.get("description") or "")[:2000], p.get("@id")))
        if is_new and p.get("severity") in ("Severe", "Extreme"):
            title = f'Weather: {p.get("event")}'
            delivered = notify(title, p.get("headline") or "", "/today")
            conn.execute("INSERT INTO alerts (created_at, external_id, title, message, delivered) VALUES (?,?,?,?,?)",
                         (time.time(), eid, title, p.get("headline"), delivered))
    conn.commit()


# ---------------------------------------------------------------- digest

def day_bounds(day: datetime) -> tuple[float, float]:
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def volume_note(calls: int, prior: list[int], partial: bool, threshold: float = 0.3) -> str:
    """Busy/quiet is decided here, not by the LLM: compare today's calls with the median of the
    previous days over the same span. Empty string when the day is ordinary (the usual case)."""
    prior = [p for p in prior if p > 0]
    if len(prior) < 3:
        return ""
    typical = sorted(prior)[len(prior) // 2]
    if calls >= typical * (1 + threshold):
        word = "busier"
    elif calls <= typical * (1 - threshold):
        word = "quieter"
    else:
        return ""
    span = " by this time of day" if partial else ""
    return f"{word} than usual: {calls} radio calls vs about {typical} on a typical day{span}"


def prior_call_counts(conn, day: datetime, upto: float, days: int = 7) -> list[int]:
    """Calls on each of the previous `days` days, from midnight to the same time of day as `upto`."""
    lo, _ = day_bounds(day)
    span = upto - lo
    out = []
    for n in range(1, days + 1):
        plo, _ = day_bounds(day - timedelta(days=n))
        out.append(conn.execute("SELECT COUNT(*) FROM calls WHERE started_at>=? AND started_at<?",
                                (plo, plo + span)).fetchone()[0])
    return out


def write_digest(conn, day: datetime) -> None:
    lo, hi = day_bounds(day)
    calls = [dict(r) for r in conn.execute("SELECT department, channel FROM calls WHERE started_at>=? AND started_at<?", (lo, hi))]
    incs = [dict(r) for r in conn.execute(
        "SELECT * FROM incidents WHERE first_call_at>=? AND first_call_at<? ORDER BY first_call_at", (lo, hi))]
    wx = [dict(r) for r in conn.execute(
        "SELECT severity, headline FROM external_events WHERE COALESCE(ends_at, 1e12) >= ? AND COALESCE(starts_at,0) < ?", (lo, hi))]
    stats = {
        "calls": len(calls),
        "incidents": len(incs),
        "near": sum(1 for i in incs if i["near"]),
        "by_category": dict(Counter(i["category"] for i in incs).most_common()),
        "busiest_channels": [f"{k} ({v})" for k, v in Counter(c["channel"] for c in calls).most_common(3)],
    }
    if not incs:
        text = f"Nothing that added up to a notable incident so far ({stats['calls']} radio calls logged)."
    else:
        listed = [i for i in incs if i["near"] or i["interest"] >= 2]
        lines = [f'- {"NEAR " if i["near"] else ""}interest {i["interest"]} {i["category"]} '
                 f'{hhmm(i["first_call_at"])}: {i["title"]} @ {i["location"] or "?"} -- {i["summary"]}' for i in listed]
        now = time.time()
        partial = now < hi
        volume = volume_note(stats["calls"], prior_call_counts(conn, day, min(now, hi)), partial)
        stats["volume"] = volume
        headlines = "; ".join(w["headline"] for w in wx if w["headline"])
        facts = (f"Date: {day:%A %B %d}. {stats['near']} incident(s) near {config.HOME_NAME}.\n"
                 + (f"Volume: {volume}\n" if volume else "")
                 + (f"Weather alerts: {headlines}\n" if headlines else "")
                 + "\nIncidents:\n" + "\n".join(lines))
        text, _ = llm.chat(DIGEST_SYSTEM, facts, temperature=0.1)
    conn.execute("INSERT INTO digests (day, updated_at, text, stats) VALUES (?,?,?,?) ON CONFLICT(day) DO UPDATE "
                 "SET updated_at=excluded.updated_at, text=excluded.text, stats=excluded.stats",
                 (day.strftime("%Y-%m-%d"), time.time(), text.strip(), json.dumps(stats)))
    conn.commit()


_progress_run: dict = {}


def progress(conn, phase: str, **extra) -> None:
    """Live state for the System page; cleared (phase='idle') at the end of a run."""
    set_status(conn, "analyze_progress", json.dumps({**_progress_run, "phase": phase, "at": time.time(), **extra}))
    conn.commit()


def take_request() -> dict | None:
    """Consume a web-UI request file, if any. Deleted first so a crash can't make the .path unit loop."""
    try:
        raw = REQUEST_FILE.read_text()
        REQUEST_FILE.unlink()
    except FileNotFoundError:
        return None
    try:
        return json.loads(raw) or {}
    except ValueError:
        return {}


def setup_logging() -> None:
    from logging.handlers import RotatingFileHandler
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2))
    except OSError:  # e.g. run by hand as another user
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main() -> None:
    setup_logging()
    conn = connect(DATA_DIR / "calls.db")
    req = take_request()
    digest_only = "--digest-only" in sys.argv or (req or {}).get("mode") == "digest"
    trigger = "manual" if req is not None else ("cli" if sys.stdin.isatty() else "timer")
    mode = "digest" if digest_only else "full"
    now = time.time()
    run = conn.execute("INSERT INTO analyzer_runs (started_at, trigger, mode) VALUES (?,?,?)",
                       (now, trigger, mode)).lastrowid
    _progress_run.update(run=run, started=now, trigger=trigger, mode=mode)
    log.info("run %d start (trigger=%s, mode=%s)", run, trigger, mode)
    err = None
    stats: dict = {}
    try:
        if not digest_only:
            progress(conn, "collecting calls")
            stats = analyze_calls(conn, now)
        progress(conn, "weather (NWS)")
        fetch_nws(conn)
        today = datetime.now()
        progress(conn, "writing digest")
        if today.hour == 0:  # finish yesterday's digest with its last hour included
            write_digest(conn, today - timedelta(days=1))
        write_digest(conn, today)
    except Exception as e:
        err = repr(e)
        log.exception("analyzer run failed")
    conn.execute("UPDATE analyzer_runs SET finished_at=?, from_call_id=?, to_call_id=?, calls=?, incidents_new=?, "
                 "incidents_updated=?, llm_seconds=?, error=? WHERE id=?",
                 (time.time(), stats.get("from"), stats.get("to"), stats.get("calls"), stats.get("new"),
                  stats.get("updated"), stats.get("llm_s"), err, run))
    progress(conn, "idle", result="error" if err else "ok", finished=time.time())
    log.info("run %d done: %s%s", run, stats, f" ERROR {err}" if err else "")
    sys.exit(1 if err else 0)


if __name__ == "__main__":
    main()
