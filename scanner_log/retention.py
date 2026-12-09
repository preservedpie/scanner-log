"""Data retention and cleanup.

What's kept, per call (first matching class wins; 0 days = keep forever):

  pinned     📌 on the call or its incident        audio and record kept forever
  important  in a near-home or interest 3+ incident audio: max(important_audio_days, audio_days)
  paged      paging tones found                     audio: audio_days
  log        log-only channel                       audio: log_audio_days
  nospeech   no speech, no tones, in no incident    audio: nospeech_audio_days; row: nospeech_records_days
  normal     everything else                        audio: audio_days

Records (call rows + transcript): records_days (default forever) for calls in no incident and not
pinned; incidents older than incidents_days (default forever) are deleted unless pinned, which then
frees their calls for the record rules. Analyzer run history: runs_days.

Housekeeping on every run: audio files on disk that no row points to (older than an hour) are
deleted, rows pointing at a missing file are cleared, empty folders removed, the WAL checkpointed
and the search index optimized. VACUUM only on request.

The policy lives in the `settings` table (edited on /storage) over env defaults. The recorder's
housekeeper thread runs `run()` hourly and when the web app drops DATA_DIR/cleanup.request; the
web app only plans (dry run) and requests. Deleting is irreversible, so nothing here runs from a
page load.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("scanner-log")

DAY = 86400
REQUEST = "cleanup.request"
ORPHAN_GRACE = 3600            # s: don't touch files younger than this (a call may be mid-save)

FIELDS = {  # key: (default, label, help)
    "audio_days": (int(os.environ.get("AUDIO_RETAIN_DAYS", "90")), "Audio, normal calls",
                   "Calls with speech that aren't part of a notable incident."),
    "important_audio_days": (365, "Audio, important calls",
                             "Calls in a near-home or interest 3+ incident. Never shorter than normal audio."),
    "log_audio_days": (30, "Audio, log-only channels", "Channels set to 'log' on the Channels page."),
    "nospeech_audio_days": (14, "Audio, no-speech calls",
                            "Nothing transcribed, no paging tones, in no incident: mostly keying up and noise."),
    "nospeech_records_days": (90, "Rows of no-speech calls",
                              "Delete those calls entirely (they still count in Trends until then)."),
    "records_days": (0, "Transcripts and call rows",
                     "All other calls that aren't in an incident or pinned. 0 = keep forever."),
    "incidents_days": (0, "Incidents", "Incidents (and their alerts) not pinned. 0 = keep forever."),
    "runs_days": (180, "Analyzer run history", "Rows on the System page's run history."),
}


def policy(conn) -> dict[str, int]:
    p = {k: v[0] for k, v in FIELDS.items()}
    for k, v in conn.execute("SELECT key, value FROM settings WHERE key LIKE 'retention.%'"):
        k = k.split(".", 1)[1]
        if k in p:
            try:
                p[k] = max(0, int(v))
            except ValueError:
                pass
    return p


def save_policy(conn, values: dict[str, str]) -> dict[str, int]:
    for k in FIELDS:
        if k in values and str(values[k]).strip() != "":
            conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                         "SET value=excluded.value, updated_at=excluded.updated_at",
                         (f"retention.{k}", str(max(0, int(values[k]))), time.time()))
    conn.commit()
    return policy(conn)


# ------------------------------------------------------------------ classification (pure)

def fill_sizes(rows: list[dict], data_dir: Path | None) -> None:
    """Rows saved before audio_bytes existed: stat the file (the first cleanup run stores the sizes)."""
    for c in rows:
        if c["audio_path"] and not c["bytes"] and data_dir is not None:
            try:
                c["bytes"] = (data_dir / "audio" / c["audio_path"]).stat().st_size
            except OSError:
                pass


def call_class(c: dict) -> str:
    if c["pinned"]:
        return "pinned"
    if c["important"]:
        return "important"
    if c["paged"]:
        return "paged"
    if c["mode"] == "log":
        return "log"
    if c["nospeech"]:
        return "nospeech"
    return "normal"


def audio_limit(cls: str, p: dict[str, int]) -> int:
    """Days to keep this class's audio; 0 = forever."""
    if cls == "pinned":
        return 0
    if cls == "important":
        a, b = p["important_audio_days"], p["audio_days"]
        return 0 if 0 in (a, b) else max(a, b)
    return {"log": p["log_audio_days"], "nospeech": p["nospeech_audio_days"]}.get(cls, p["audio_days"])


def record_limit(c: dict, cls: str, p: dict[str, int]) -> int:
    """Days to keep the call row itself; 0 = forever. Calls in an incident stay with it."""
    if cls == "pinned" or c["in_incident"]:
        return 0
    if cls == "nospeech":
        n, r = p["nospeech_records_days"], p["records_days"]
        return n if n and (not r or n < r) else r
    return p["records_days"]


def expired(started_at: float, days: int, now: float) -> bool:
    return days > 0 and started_at < now - days * DAY


# ------------------------------------------------------------------ plan

CLASSIFY = """
SELECT c.id, c.started_at, c.audio_path, COALESCE(c.audio_bytes, 0) AS bytes, c.mode, c.department,
       COALESCE(c.keep, 0) OR EXISTS (SELECT 1 FROM incident_calls ic JOIN incidents i ON i.id = ic.incident_id
                                       WHERE ic.call_id = c.id AND i.keep = 1) AS pinned,
       EXISTS (SELECT 1 FROM incident_calls ic JOIN incidents i ON i.id = ic.incident_id
               WHERE ic.call_id = c.id AND (i.near = 1 OR i.interest >= 3)) AS important,
       EXISTS (SELECT 1 FROM incident_calls ic WHERE ic.call_id = c.id) AS in_incident,
       EXISTS (SELECT 1 FROM call_tones t WHERE t.call_id = c.id) AS paged,
       (c.mode IS NULL AND c.transcribed_at IS NOT NULL AND c.transcribe_error IS NULL
        AND COALESCE(TRIM(c.transcript), '') = '') AS nospeech
FROM calls c
"""


@dataclass
class Plan:
    policy: dict
    audio: list[tuple[int, str, int, str]] = field(default_factory=list)     # id, path, bytes, class
    rows: list[tuple[int, str | None, int, str]] = field(default_factory=list)
    incidents: list[int] = field(default_factory=list)
    runs: int = 0

    def summary(self) -> dict:
        out: dict = {"audio": {}, "rows": {}, "incidents": len(self.incidents), "runs": self.runs}
        for kind, items in (("audio", self.audio), ("rows", self.rows)):
            for _, _, b, cls in items:
                s = out[kind].setdefault(cls, {"n": 0, "bytes": 0})
                s["n"] += 1
                s["bytes"] += b
        out["audio_bytes"] = sum(b for _, _, b, _ in self.audio) + sum(b for _, p, b, _ in self.rows if p)
        out["calls_deleted"] = len(self.rows)
        return out


def plan(conn, p: dict[str, int] | None = None, now: float | None = None, data_dir: Path | None = None) -> Plan:
    p, now = p or policy(conn), now or time.time()
    pl = Plan(p)
    # Incidents first: calls of an incident that's going away are judged as calls in no incident.
    if p["incidents_days"]:
        pl.incidents = [r[0] for r in conn.execute(
            "SELECT id FROM incidents WHERE COALESCE(keep, 0) = 0 AND last_call_at < ?", (now - p["incidents_days"] * DAY,))]
    gone = set(pl.incidents)
    gone_calls = set()
    if gone:
        q = ",".join("?" * len(gone))
        others = {r[0] for r in conn.execute(
            f"SELECT call_id FROM incident_calls WHERE incident_id NOT IN ({q})", list(gone))}
        gone_calls = {r[0] for r in conn.execute(
            f"SELECT call_id FROM incident_calls WHERE incident_id IN ({q})", list(gone))} - others
    rows = [dict(r) for r in conn.execute(CLASSIFY)]
    for c in rows:
        if c["id"] in gone_calls:
            c["in_incident"] = c["important"] = 0
        cls = call_class(c)
        if expired(c["started_at"], record_limit(c, cls, p), now):
            fill_sizes([c], data_dir)
            pl.rows.append((c["id"], c["audio_path"], c["bytes"], cls))
        elif c["audio_path"] and expired(c["started_at"], audio_limit(cls, p), now):
            fill_sizes([c], data_dir)
            pl.audio.append((c["id"], c["audio_path"], c["bytes"], cls))
    if p["runs_days"]:
        pl.runs = conn.execute("SELECT COUNT(*) FROM analyzer_runs WHERE started_at < ?",
                               (now - p["runs_days"] * DAY,)).fetchone()[0]
    return pl


def purge_plan(conn, department: str, scope: str, data_dir: Path | None = None) -> Plan:
    """Everything of one department, any age: its audio ('audio') or its calls that aren't in an
    incident or pinned ('all'; audio of the rest goes too)."""
    pl = Plan(policy(conn))
    rows = [dict(r) for r in conn.execute(CLASSIFY + " WHERE c.department = ?", (department,))]
    fill_sizes(rows, data_dir)
    for c in rows:
        cls = call_class(c)
        if cls == "pinned":
            continue
        if scope == "all" and not c["in_incident"]:
            pl.rows.append((c["id"], c["audio_path"], c["bytes"], cls))
        elif c["audio_path"]:
            pl.audio.append((c["id"], c["audio_path"], c["bytes"], cls))
    return pl


# ------------------------------------------------------------------ apply

def _unlink(data_dir: Path, rel: str | None) -> None:
    if rel:
        (data_dir / "audio" / rel).unlink(missing_ok=True)


def apply(conn, pl: Plan, data_dir: Path, now: float | None = None) -> dict:
    now = now or time.time()
    for i in range(0, len(pl.audio), 500):
        batch = pl.audio[i:i + 500]
        for _, rel, _, _ in batch:
            _unlink(data_dir, rel)
        conn.executemany("UPDATE calls SET audio_path = NULL WHERE id = ?", [(cid,) for cid, *_ in batch])
        conn.commit()
    if pl.incidents:
        for i in range(0, len(pl.incidents), 500):
            ids = pl.incidents[i:i + 500]
            q = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM alerts WHERE incident_id IN ({q})", ids)
            conn.execute(f"DELETE FROM incident_calls WHERE incident_id IN ({q})", ids)
            conn.execute(f"DELETE FROM incidents WHERE id IN ({q})", ids)
        conn.commit()
    for i in range(0, len(pl.rows), 500):
        batch = pl.rows[i:i + 500]
        for _, rel, _, _ in batch:
            _unlink(data_dir, rel)
        ids = [cid for cid, *_ in batch]
        q = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM call_tones WHERE call_id IN ({q})", ids)
        conn.execute(f"DELETE FROM incident_calls WHERE call_id IN ({q})", ids)
        conn.execute(f"DELETE FROM calls WHERE id IN ({q})", ids)        # FTS trigger removes it from search
        conn.commit()
    if pl.runs and pl.policy.get("runs_days"):
        conn.execute("DELETE FROM analyzer_runs WHERE started_at < ?", (now - pl.policy["runs_days"] * DAY,))
        conn.commit()
    return pl.summary()


def housekeeping(conn, data_dir: Path, now: float | None = None, vacuum: bool = False) -> dict:
    """Orphan files, missing files, empty folders, sizes for old rows, DB upkeep."""
    now = now or time.time()
    audio = data_dir / "audio"
    known = {r[0] for r in conn.execute("SELECT audio_path FROM calls WHERE audio_path IS NOT NULL")}
    orphans = orphan_bytes = 0
    on_disk = set()
    for root, dirs, files in os.walk(audio, topdown=False):
        for n in files:
            pth = Path(root) / n
            rel = str(pth.relative_to(audio))
            on_disk.add(rel)
            if rel not in known:
                try:
                    st = pth.stat()
                    if st.st_mtime < now - ORPHAN_GRACE:
                        pth.unlink()
                        orphans += 1
                        orphan_bytes += st.st_size
                except OSError:
                    pass
        if root != str(audio):
            try:
                os.rmdir(root)            # only succeeds when empty
            except OSError:
                pass
    missing = [rel for rel in known if rel not in on_disk]
    # A row saved in the last moments may not be on disk yet only if we raced the writer: skip recent rows.
    cleared = 0
    for i in range(0, len(missing), 500):
        b = missing[i:i + 500]
        q = ",".join("?" * len(b))
        cleared += conn.execute(f"UPDATE calls SET audio_path = NULL WHERE audio_path IN ({q}) AND started_at < ?",
                                (*b, now - ORPHAN_GRACE)).rowcount
    conn.commit()
    # sizes for rows saved before audio_bytes existed
    sized = 0
    for cid, rel in conn.execute("SELECT id, audio_path FROM calls WHERE audio_path IS NOT NULL AND audio_bytes IS NULL").fetchall():
        try:
            conn.execute("UPDATE calls SET audio_bytes = ? WHERE id = ?", ((audio / rel).stat().st_size, cid))
            sized += 1
        except OSError:
            pass
    conn.commit()
    conn.execute("INSERT INTO calls_fts(calls_fts) VALUES ('optimize')")
    conn.commit()
    conn.execute("PRAGMA optimize")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    out = {"orphans": orphans, "orphan_bytes": orphan_bytes, "missing_cleared": cleared, "sized": sized}
    if vacuum:
        before = db_bytes(data_dir)
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        out["vacuum_saved"] = max(0, before - db_bytes(data_dir))
    return out


def db_bytes(data_dir: Path) -> int:
    return sum(p.stat().st_size for p in data_dir.glob("calls.db*") if p.is_file())


# ------------------------------------------------------------------ runs (called by the recorder's housekeeper)

def request(data_dir: Path, **what) -> None:
    """Web app: ask the recorder's housekeeper to run now (it owns the deleting)."""
    tmp = data_dir / (REQUEST + ".tmp")
    tmp.write_text(json.dumps(what))
    tmp.replace(data_dir / REQUEST)


def take_request(data_dir: Path) -> dict | None:
    f = data_dir / REQUEST
    try:
        what = json.loads(f.read_text() or "{}")
    except FileNotFoundError:
        return None
    except ValueError:
        what = {}
    f.unlink(missing_ok=True)
    return what


def run(conn, data_dir: Path, trigger: str = "hourly", what: dict | None = None) -> dict:
    what = what or {}
    t0 = time.time()
    rid = conn.execute("INSERT INTO cleanup_runs (started_at, trigger, request) VALUES (?,?,?)",
                       (t0, trigger, json.dumps(what) if what else None)).lastrowid
    conn.commit()
    try:
        if what.get("action") == "purge":
            out = {"purge": what.get("department"), "scope": what.get("scope")}
            out.update(apply(conn, purge_plan(conn, what["department"], what.get("scope", "audio"), data_dir), data_dir))
        else:
            out = apply(conn, plan(conn, data_dir=data_dir), data_dir)
        out["housekeeping"] = housekeeping(conn, data_dir, vacuum=what.get("action") == "vacuum")
        err = None
    except Exception as e:  # keep the recorder alive; the run shows the error on /storage
        log.exception("cleanup failed")
        out, err = {}, str(e)[:500]
    conn.execute("UPDATE cleanup_runs SET finished_at=?, summary=?, error=? WHERE id=?",
                 (time.time(), json.dumps(out), err, rid))
    conn.commit()
    log.info("cleanup (%s) in %.1fs: %s%s", trigger, time.time() - t0, json.dumps(out)[:400], f" ERROR {err}" if err else "")
    return out


# ------------------------------------------------------------------ overview for /storage

AGE_BUCKETS = [(1, "today"), (7, "1–7 days"), (30, "8–30 days"), (90, "31–90 days"), (365, "91–365 days"), (10 ** 6, "older")]
CLASSES = ["pinned", "important", "paged", "normal", "log", "nospeech"]


def overview(conn, now: float | None = None, data_dir: Path | None = None) -> dict:
    """Audio bytes/count by class x age, and what the policy settles at."""
    now = now or time.time()
    p = policy(conn)
    grid = {c: [[0, 0] for _ in AGE_BUCKETS] for c in CLASSES}
    week = {c: 0 for c in CLASSES}
    rows = {c: 0 for c in CLASSES}
    rows_ = [dict(r) for r in conn.execute(CLASSIFY)]
    fill_sizes(rows_, data_dir)
    for c in rows_:
        cls = call_class(c)
        rows[cls] += 1
        if not c["audio_path"]:
            continue
        b = c["bytes"] or 0
        age = (now - c["started_at"]) / DAY
        k = next(i for i, (d, _) in enumerate(AGE_BUCKETS) if age <= d)
        grid[cls][k][0] += 1
        grid[cls][k][1] += b
        if age <= 7:
            week[cls] += b
    span = min(7.0, max(1 / 24, (now - (conn.execute("SELECT MIN(started_at) FROM calls").fetchone()[0] or now)) / DAY))
    steady, growing = 0, 0
    for cls in CLASSES:
        per_day = week[cls] / span
        lim = audio_limit(cls, p)
        if lim:
            steady += per_day * lim
        else:
            growing += per_day * 365
    return {"policy": p, "grid": grid, "rows": rows, "buckets": [b for _, b in AGE_BUCKETS],
            "per_day": sum(week.values()) / span, "steady": steady, "growing_per_year": growing,
            "audio_total": sum(x[1] for g in grid.values() for x in g),
            "audio_files": sum(x[0] for g in grid.values() for x in g)}
